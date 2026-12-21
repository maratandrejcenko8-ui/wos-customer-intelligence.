"""Аккаунты WOS VoC: вход по коду (Telegram-бот или почта), сохранённые разборы, баланс.
Подключение в app.py (в конце): import accounts / app.include_router(accounts.router)
Включается переменной REGISTRATION=on и хотя бы одним способом входа:
  TELEGRAM_BOT_TOKEN (бесплатно, работает на бесплатном Render) или SMTP_USER + SMTP_PASS (нужен платный Render)."""
import hashlib, hmac, json, os, re, secrets, smtplib, sqlite3, ssl, threading, time
import urllib.request
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

DATA_DIR = Path(os.getenv('DATA_DIR') or (Path(__file__).parent / 'data'))
DB_PATH = DATA_DIR / 'accounts.sqlite3'
POLICY_VERSION = '2026-12-22'
COOKIE = 'wos_session'
CODE_TTL, SESSION_TTL, MAX_ATTEMPTS, RESEND_AFTER = 600, 30 * 86400, 5, 60
MAX_REPORTS, MAX_REPORT_BYTES = 50, 400000
EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$')

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
  consent_at INTEGER NOT NULL, policy_version TEXT NOT NULL, credits INTEGER NOT NULL DEFAULT 0, last_login INTEGER, label TEXT, pw_hash TEXT);
CREATE TABLE IF NOT EXISTS codes(email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, salt TEXT NOT NULL, expires INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, sent_at INTEGER NOT NULL, consent_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tg_logins(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL, consent_at INTEGER NOT NULL, tg_id INTEGER,
  label TEXT, code_hash TEXT, salt TEXT, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL, title TEXT NOT NULL, total INTEGER NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_reports_user ON reports(user_id, created_at);
"""
_ready = False
_lock = threading.Lock()
_hits = {}
_tg = {'user': None, 'hook': False}


class MailError(Exception):
    pass


@contextmanager
def db():
    global _ready
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        if not _ready:
            conn.executescript(SCHEMA)
            for col in ('label TEXT', 'pw_hash TEXT'):
                try:
                    conn.execute('ALTER TABLE users ADD COLUMN ' + col)
                except sqlite3.OperationalError:
                    pass
            conn.commit()
            _ready = True
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def smtp_ready():
    return bool(os.getenv('SMTP_USER', '').strip() and os.getenv('SMTP_PASS', '').strip())


def tg_token():
    return os.getenv('TELEGRAM_BOT_TOKEN', '').strip()


def enabled():
    return os.getenv('REGISTRATION', '').strip().lower() in ('on', '1', 'true', 'yes')


# ---- почта (нужен платный Render: на бесплатном SMTP-порты закрыты) ----
def send_mail(to, code):
    user = os.getenv('SMTP_USER', '').strip()
    host = os.getenv('SMTP_HOST', 'smtp.mail.me.com').strip()
    port = int(os.getenv('SMTP_PORT', '587') or 587)
    frm = (os.getenv('SMTP_FROM') or user).strip()
    site = os.getenv('SITE_URL', '').strip().rstrip('/')
    msg = EmailMessage()
    msg['Subject'] = 'Код входа WOS VoC: %s' % code
    msg['From'] = 'WOS VoC <%s>' % frm
    msg['To'] = to
    msg.set_content('Ваш код для входа в WOS VoC: %s\n\nКод действует 10 минут. Если вы не запрашивали код, просто проигнорируйте это письмо.\n'
                    'Мы используем вашу почту только для входа и связи по аккаунту.%s\n' % (code, ('\nПолитика конфиденциальности: ' + site + '/#privacy') if site else ''))
    try:
        ctx = ssl.create_default_context()
        s = smtplib.SMTP_SSL(host, port, timeout=10, context=ctx) if port == 465 else smtplib.SMTP(host, port, timeout=10)
        try:
            if port != 465:
                s.starttls(context=ctx)
            s.login(user, os.getenv('SMTP_PASS', ''))
            s.send_message(msg)
        finally:
            try:
                s.quit()
            except Exception:
                pass
    except Exception as e:
        print('mail error: %s %s (host=%s port=%s user=%s)' % (type(e).__name__, str(e)[:200], host, port, user), flush=True)
        raise MailError(type(e).__name__)


# ---- Telegram-бот (бесплатно, только HTTPS) ----
def tg_api(method, payload, timeout=10):
    req = urllib.request.Request('https://api.telegram.org/bot%s/%s' % (tg_token(), method),
                                 data=json.dumps(payload).encode('utf-8'), headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def tg_secret():
    return hashlib.sha256(('wos-hook:' + tg_token()).encode()).hexdigest()[:32]


def tg_username():
    if _tg['user']:
        return _tg['user']
    try:
        u = (tg_api('getMe', {}).get('result') or {}).get('username')
    except Exception as e:
        print('telegram getMe error: %s %s' % (type(e).__name__, str(e)[:100]), flush=True)
        u = None
    if u:
        _tg['user'] = u
    return u


def tg_say(chat_id, text):
    try:
        tg_api('sendMessage', {'chat_id': chat_id, 'text': text})
    except Exception as e:
        print('telegram send error: %s %s' % (type(e).__name__, str(e)[:100]), flush=True)


def _base(request):
    site = os.getenv('SITE_URL', '').strip().rstrip('/')
    if site:
        return site
    return 'https://' + (request.headers.get('x-forwarded-host') or request.headers.get('host') or '')


def tg_hook(base):
    if _tg['hook'] or not tg_token():
        return
    _tg['hook'] = True

    def run():
        try:
            r = tg_api('setWebhook', {'url': base + '/api/tg/webhook', 'secret_token': tg_secret(), 'allowed_updates': ['message']})
            if not r.get('ok'):
                _tg['hook'] = False
                print('telegram setWebhook failed: %s' % str(r)[:200], flush=True)
        except Exception as e:
            _tg['hook'] = False
            print('telegram setWebhook error: %s %s' % (type(e).__name__, str(e)[:100]), flush=True)
    threading.Thread(target=run, daemon=True).start()


# ---- общее ----
def _now():
    return int(time.time())


def _h(salt, value):
    return hashlib.sha256((salt + value).encode('utf-8')).hexdigest()


def _limit(key, limit, window=3600):
    now = time.time()
    with _lock:
        hits = [t for t in _hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            raise HTTPException(429, 'Слишком много попыток. Попробуйте позже.')
        hits.append(now)
        _hits[key] = hits
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
                _hits.pop(k, None)


def _undo(key):
    with _lock:
        if _hits.get(key):
            _hits[key].pop()


def _ip(request):
    fwd = request.headers.get('x-forwarded-for', '').split(',')[0].strip()
    return fwd or (request.client.host if request.client else 'anon')


def _csrf(request):
    if request.headers.get('x-requested-with') != 'wos':
        raise HTTPException(403, 'Запрос отклонён.')


def _need_enabled():
    if not enabled():
        raise HTTPException(503, 'Регистрация сейчас недоступна.')


def _norm_email(v):
    e = str(v or '').strip().lower()
    if not EMAIL_RE.match(e) or len(e) > 254:
        raise HTTPException(400, 'Проверьте адрес почты.')
    return e


def get_user(request):
    token = request.cookies.get(COOKIE, '')
    if not token or len(token) > 100:
        return None
    with db() as conn:
        row = conn.execute('SELECT u.id,u.email,u.credits,u.label FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?',
                           (hashlib.sha256(token.encode()).hexdigest(), _now())).fetchone()
    return dict(row) if row else None


def _need_user(request):
    u = get_user(request)
    if not u:
        raise HTTPException(401, 'Войдите в аккаунт.')
    return u


def _public(u):
    return {'email': u['email'], 'label': u.get('label') or u['email'], 'credits': u['credits']}


def _start_session(conn, request, response, ident, label, consent_at):
    now = _now()
    u = conn.execute('SELECT id,email,credits,label FROM users WHERE email=?', (ident,)).fetchone()
    if not u:
        cur = conn.execute('INSERT INTO users(email,created_at,consent_at,policy_version,last_login,label) VALUES(?,?,?,?,?,?)',
                           (ident, now, consent_at, POLICY_VERSION, now, label))
        u = {'id': cur.lastrowid, 'email': ident, 'credits': 0, 'label': label}
    else:
        u = dict(u)
        u['label'] = label or u.get('label')
        conn.execute('UPDATE users SET last_login=?, label=? WHERE id=?', (now, u['label'], u['id']))
    conn.execute('DELETE FROM sessions WHERE expires<?', (now,))
    token = secrets.token_urlsafe(32)
    conn.execute('INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)', (hashlib.sha256(token.encode()).hexdigest(), u['id'], now + SESSION_TTL))
    secure = request.headers.get('x-forwarded-proto', request.url.scheme) == 'https'
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite='lax', secure=secure, path='/')
    return u


router = APIRouter(prefix='/api')


@router.get('/auth/status')
def auth_status(request: Request):
    on = enabled()
    u = get_user(request) if on else None
    if on and tg_token():
        tg_hook(_base(request))
    return {'enabled': on, 'methods': {'telegram': bool(tg_token()), 'email': True}, 'user': _public(u) if u else None}


# ---- вход по почте и паролю (без писем и внешних сервисов) ----
def _pw_hash(pw):
    salt = secrets.token_hex(16)
    return 'scrypt$%s$%s' % (salt, hashlib.scrypt(pw.encode('utf-8'), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32).hex())


def _pw_check(pw, stored):
    try:
        _, salt, h = stored.split('$')
        calc = hashlib.scrypt(pw.encode('utf-8'), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32).hex()
        return hmac.compare_digest(calc, h)
    except Exception:
        return False


_dummy = {}


def _dummy_hash():
    if 'h' not in _dummy:
        _dummy['h'] = _pw_hash('dummy-password')
    return _dummy['h']


def _pw_value(body):
    pw = str(body.get('password') or '')
    if len(pw) < 8 or len(pw) > 128:
        raise HTTPException(400, 'Пароль: от 8 до 128 символов.')
    return pw


@router.post('/auth/email/register')
def email_register(request: Request, response: Response, body: dict):
    _csrf(request)
    _need_enabled()
    email = _norm_email(body.get('email'))
    pw = _pw_value(body)
    if body.get('consent') is not True:
        raise HTTPException(400, 'Нужно согласие на обработку данных.')
    _limit(('rgip', _ip(request)), 10)
    ph = _pw_hash(pw)
    try:
        with db() as conn:
            if conn.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
                raise HTTPException(409, 'Эта почта уже зарегистрирована. Войдите по паролю.')
            u = _start_session(conn, request, response, email, email, _now())
            conn.execute('UPDATE users SET pw_hash=? WHERE id=?', (ph, u['id']))
    except sqlite3.IntegrityError:
        raise HTTPException(409, 'Эта почта уже зарегистрирована. Войдите по паролю.')
    return {'user': _public(u)}


@router.post('/auth/email/login')
def email_login(request: Request, response: Response, body: dict):
    _csrf(request)
    _need_enabled()
    email = _norm_email(body.get('email'))
    pw = _pw_value(body)
    _limit(('lgip', _ip(request)), 30)
    _limit(('lgem', email), 10)
    with db() as conn:
        row = conn.execute('SELECT id,pw_hash FROM users WHERE email=?', (email,)).fetchone()
        stored = row['pw_hash'] if row and row['pw_hash'] else None
        ok = _pw_check(pw, stored or _dummy_hash())
        if not (ok and stored):
            raise HTTPException(400, 'Неверная почта или пароль.')
        u = _start_session(conn, request, response, email, None, _now())
    return {'user': _public(u)}


# ---- вход по почте (код на почту; нужен SMTP, сейчас не используется) ----
@router.post('/auth/request')
def auth_request(request: Request, body: dict):
    _csrf(request)
    _need_enabled()
    if not smtp_ready():
        raise HTTPException(503, 'Вход по почте сейчас недоступен.')
    email = _norm_email(body.get('email'))
    if body.get('consent') is not True:
        raise HTTPException(400, 'Нужно согласие на обработку данных.')
    _limit(('ip', _ip(request)), 20)
    _limit(('em', email), 5)
    now = _now()
    with db() as conn:
        old = conn.execute('SELECT sent_at FROM codes WHERE email=?', (email,)).fetchone()
        if old and now - old['sent_at'] < RESEND_AFTER:
            raise HTTPException(429, 'Код уже отправлен. Повторить можно через минуту.')
        code = '%06d' % secrets.randbelow(10 ** 6)
        salt = secrets.token_hex(8)
    try:
        send_mail(email, code)
    except MailError:
        _undo(('ip', _ip(request)))
        _undo(('em', email))
        raise HTTPException(502, 'Не удалось отправить письмо. Проверьте адрес или попробуйте позже.')
    with db() as conn:
        conn.execute('INSERT OR REPLACE INTO codes(email,code_hash,salt,expires,attempts,sent_at,consent_at) VALUES(?,?,?,?,0,?,?)',
                     (email, _h(salt, code), salt, now + CODE_TTL, now, now))
    return {'ok': True}


@router.post('/auth/verify')
def auth_verify(request: Request, response: Response, body: dict):
    _csrf(request)
    _need_enabled()
    email = _norm_email(body.get('email'))
    code = re.sub(r'\D', '', str(body.get('code') or ''))
    _limit(('ipv', _ip(request)), 40)
    now = _now()
    with db() as conn:
        row = conn.execute('SELECT * FROM codes WHERE email=?', (email,)).fetchone()
        if not row or row['expires'] < now:
            raise HTTPException(400, 'Код не найден или устарел. Запросите новый.')
        if row['attempts'] >= MAX_ATTEMPTS:
            conn.execute('DELETE FROM codes WHERE email=?', (email,))
            conn.commit()
            raise HTTPException(400, 'Слишком много неверных попыток. Запросите новый код.')
        if len(code) != 6 or not hmac.compare_digest(_h(row['salt'], code), row['code_hash']):
            conn.execute('UPDATE codes SET attempts=attempts+1 WHERE email=?', (email,))
            conn.commit()
            raise HTTPException(400, 'Неверный код.')
        conn.execute('DELETE FROM codes WHERE email=?', (email,))
        u = _start_session(conn, request, response, email, None, row['consent_at'])
    return {'user': _public(u)}


# ---- вход через Telegram-бота ----
@router.post('/auth/tg/start')
def tg_start(request: Request, body: dict):
    _csrf(request)
    _need_enabled()
    if not tg_token():
        raise HTTPException(503, 'Вход через Telegram сейчас недоступен.')
    if body.get('consent') is not True:
        raise HTTPException(400, 'Нужно согласие на обработку данных.')
    _limit(('tgip', _ip(request)), 20)
    uname = tg_username()
    if not uname:
        _undo(('tgip', _ip(request)))
        raise HTTPException(502, 'Telegram сейчас недоступен. Попробуйте позже.')
    tg_hook(_base(request))
    nonce = secrets.token_urlsafe(9)
    now = _now()
    with db() as conn:
        conn.execute('DELETE FROM tg_logins WHERE expires<?', (now,))
        conn.execute('INSERT INTO tg_logins(nonce,expires,consent_at) VALUES(?,?,?)', (nonce, now + CODE_TTL, now))
    return {'nonce': nonce, 'link': 'https://t.me/%s?start=%s' % (uname, nonce)}


@router.post('/tg/webhook')
def tg_webhook(request: Request, body: dict):
    if not tg_token() or not hmac.compare_digest(request.headers.get('x-telegram-bot-api-secret-token', '').encode(), tg_secret().encode()):
        raise HTTPException(403, 'Forbidden')
    msg = body.get('message') or {}
    frm, chat = msg.get('from') or {}, msg.get('chat') or {}
    chat_id, text = chat.get('id'), str(msg.get('text') or '').strip()
    if not isinstance(chat_id, int) or chat.get('type') != 'private' or frm.get('is_bot'):
        return {'ok': True}
    try:
        _limit(('tgu', chat_id), 15)
    except HTTPException:
        return {'ok': True}
    m = re.match(r'^/start\s+([A-Za-z0-9_-]{6,64})$', text)
    if not m:
        tg_say(chat_id, 'Это бот входа на сайт WOS VoC. Вернитесь на сайт и нажмите «Войти через Telegram».')
        return {'ok': True}
    now = _now()
    reply = 'Ссылка устарела. Вернитесь на сайт и нажмите «Войти через Telegram» ещё раз.'
    with db() as conn:
        row = conn.execute('SELECT * FROM tg_logins WHERE nonce=? AND expires>?', (m.group(1), now)).fetchone()
        if row and (row['tg_id'] in (None, chat_id)):
            code = '%06d' % secrets.randbelow(10 ** 6)
            salt = secrets.token_hex(8)
            label = ('@' + str(frm['username'])[:40]) if frm.get('username') else (str(frm.get('first_name') or 'Telegram')[:40])
            conn.execute('UPDATE tg_logins SET tg_id=?,label=?,code_hash=?,salt=?,attempts=0 WHERE nonce=?', (chat_id, label, _h(salt, code), salt, m.group(1)))
            reply = 'Код для входа в WOS VoC: %s\nОн действует 10 минут. Если вы не запрашивали код, просто проигнорируйте это сообщение.' % code
    tg_say(chat_id, reply)
    return {'ok': True}


@router.post('/auth/tg/verify')
def tg_verify(request: Request, response: Response, body: dict):
    _csrf(request)
    _need_enabled()
    nonce = str(body.get('nonce') or '')[:64]
    code = re.sub(r'\D', '', str(body.get('code') or ''))
    _limit(('tgv', _ip(request)), 40)
    now = _now()
    with db() as conn:
        row = conn.execute('SELECT * FROM tg_logins WHERE nonce=?', (nonce,)).fetchone()
        if not row or row['expires'] < now:
            raise HTTPException(400, 'Ссылка устарела. Нажмите «Войти через Telegram» ещё раз.')
        if not row['tg_id'] or not row['code_hash']:
            raise HTTPException(400, 'Сначала откройте бота по ссылке и нажмите Start, затем введите код из сообщения.')
        if row['attempts'] >= MAX_ATTEMPTS:
            conn.execute('DELETE FROM tg_logins WHERE nonce=?', (nonce,))
            conn.commit()
            raise HTTPException(400, 'Слишком много неверных попыток. Начните вход заново.')
        if len(code) != 6 or not hmac.compare_digest(_h(row['salt'], code), row['code_hash']):
            conn.execute('UPDATE tg_logins SET attempts=attempts+1 WHERE nonce=?', (nonce,))
            conn.commit()
            raise HTTPException(400, 'Неверный код.')
        conn.execute('DELETE FROM tg_logins WHERE nonce=?', (nonce,))
        u = _start_session(conn, request, response, 'tg:%d' % row['tg_id'], row['label'], row['consent_at'])
    return {'user': _public(u)}


# ---- аккаунт ----
@router.post('/auth/logout')
def auth_logout(request: Request, response: Response):
    _csrf(request)
    token = request.cookies.get(COOKIE, '')
    if token:
        with db() as conn:
            conn.execute('DELETE FROM sessions WHERE token_hash=?', (hashlib.sha256(token.encode()).hexdigest(),))
    response.delete_cookie(COOKIE, path='/')
    return {'ok': True}


@router.get('/me')
def me(request: Request):
    _need_enabled()
    return {'user': _public(_need_user(request))}


@router.get('/me/reports')
def my_reports(request: Request):
    _need_enabled()
    u = _need_user(request)
    with db() as conn:
        rows = conn.execute('SELECT id,created_at,title,total FROM reports WHERE user_id=? ORDER BY created_at DESC,id DESC', (u['id'],)).fetchall()
    return {'items': [dict(r) for r in rows]}


@router.get('/me/reports/{rid}')
def my_report(rid: int, request: Request):
    _need_enabled()
    u = _need_user(request)
    with db() as conn:
        row = conn.execute('SELECT data FROM reports WHERE id=? AND user_id=?', (rid, u['id'])).fetchone()
    if not row:
        raise HTTPException(404, 'Разбор не найден.')
    return json.loads(row['data'])


@router.post('/me/reports')
def save_report(request: Request, body: dict):
    _csrf(request)
    _need_enabled()
    u = _need_user(request)
    rep = body.get('report')
    if not isinstance(rep, dict) or not isinstance(rep.get('total'), int) or rep.get('demo'):
        raise HTTPException(400, 'Нечего сохранять.')
    data = json.dumps(rep, ensure_ascii=False)
    if len(data.encode('utf-8')) > MAX_REPORT_BYTES:
        rep = {k: v for k, v in rep.items() if k != 'rows'}
        data = json.dumps(rep, ensure_ascii=False)
        if len(data.encode('utf-8')) > MAX_REPORT_BYTES:
            raise HTTPException(413, 'Отчёт слишком большой для сохранения.')
    title = str(rep.get('brand') or 'Разбор отзывов')[:80]
    with db() as conn:
        cur = conn.execute('INSERT INTO reports(user_id,created_at,title,total,data) VALUES(?,?,?,?,?)', (u['id'], _now(), title, rep['total'], data))
        conn.execute('DELETE FROM reports WHERE user_id=? AND id NOT IN (SELECT id FROM reports WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT ?)',
                     (u['id'], u['id'], MAX_REPORTS))
    return {'id': cur.lastrowid}


@router.delete('/me')
def delete_me(request: Request, response: Response):
    _csrf(request)
    _need_enabled()
    u = _need_user(request)
    with db() as conn:
        conn.execute('DELETE FROM codes WHERE email=?', (u['email'],))
        conn.execute('DELETE FROM users WHERE id=?', (u['id'],))
    response.delete_cookie(COOKIE, path='/')
    return {'deleted': True}


# ---- администратор (нужен ADMIN_KEY) ----
def _admin(request):
    key = os.getenv('ADMIN_KEY', '').strip()
    if not key:
        raise HTTPException(404, 'Not found')
    if not hmac.compare_digest(request.headers.get('x-admin-key', '').encode(), key.encode()):
        raise HTTPException(401, 'Нужен ключ администратора.')


@router.get('/admin/users')
def admin_users(request: Request):
    _admin(request)
    with db() as conn:
        rows = conn.execute('SELECT email AS id, label, credits, created_at FROM users ORDER BY created_at DESC LIMIT 200').fetchall()
    return {'items': [dict(r) for r in rows]}


@router.post('/admin/credit')
def admin_credit(request: Request, body: dict):
    _admin(request)
    ident = str(body.get('user') or body.get('email') or '').strip().lower()
    if not (EMAIL_RE.match(ident) or re.match(r'^tg:\d{1,15}$', ident)):
        raise HTTPException(400, 'Укажите почту или идентификатор вида tg:123456.')
    units = body.get('units')
    if not isinstance(units, int) or isinstance(units, bool) or not -10000 <= units <= 10000:
        raise HTTPException(400, 'Укажите целое число единиц.')
    with db() as conn:
        cur = conn.execute('UPDATE users SET credits=MAX(0,credits+?) WHERE email=?', (units, ident))
        if cur.rowcount == 0:
            raise HTTPException(404, 'Пользователь не найден.')
        credits = conn.execute('SELECT credits FROM users WHERE email=?', (ident,)).fetchone()['credits']
    return {'user': ident, 'credits': credits}
