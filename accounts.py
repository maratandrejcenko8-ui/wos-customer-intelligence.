"""Аккаунты WOS VoC: вход по коду на почту, сохранённые разборы, баланс.
Подключение в app.py (две строки в конце): import accounts / app.include_router(accounts.router)
Включается переменной REGISTRATION=on и настройками почты SMTP_USER, SMTP_PASS."""
import hashlib, hmac, json, os, re, secrets, smtplib, sqlite3, ssl, threading, time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response

DATA_DIR = Path(os.getenv('DATA_DIR') or (Path(__file__).parent / 'data'))
DB_PATH = DATA_DIR / 'accounts.sqlite3'
POLICY_VERSION = '2026-12-13'
COOKIE = 'wos_session'
CODE_TTL, SESSION_TTL, MAX_ATTEMPTS, RESEND_AFTER = 600, 30 * 86400, 5, 60
MAX_REPORTS, MAX_REPORT_BYTES = 50, 400000
EMAIL_RE = re.compile(r'^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$')

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
  consent_at INTEGER NOT NULL, policy_version TEXT NOT NULL, credits INTEGER NOT NULL DEFAULT 0, last_login INTEGER);
CREATE TABLE IF NOT EXISTS codes(email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, salt TEXT NOT NULL, expires INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, sent_at INTEGER NOT NULL, consent_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at INTEGER NOT NULL, title TEXT NOT NULL, total INTEGER NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_reports_user ON reports(user_id, created_at);
"""
_ready = False
_lock = threading.Lock()
_hits = {}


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


def enabled():
    return os.getenv('REGISTRATION', '').strip().lower() in ('on', '1', 'true', 'yes') and smtp_ready()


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
        s = smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) if port == 465 else smtplib.SMTP(host, port, timeout=15)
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
        raise MailError(type(e).__name__)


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
        row = conn.execute('SELECT u.id,u.email,u.credits FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?',
                           (hashlib.sha256(token.encode()).hexdigest(), _now())).fetchone()
    return dict(row) if row else None


def _need_user(request):
    u = get_user(request)
    if not u:
        raise HTTPException(401, 'Войдите в аккаунт.')
    return u


def _public(u):
    return {'email': u['email'], 'credits': u['credits']}


router = APIRouter(prefix='/api')


@router.get('/auth/status')
def auth_status(request: Request):
    on = enabled()
    u = get_user(request) if on else None
    return {'enabled': on, 'user': _public(u) if u else None}


@router.post('/auth/request')
def auth_request(request: Request, body: dict):
    _csrf(request)
    _need_enabled()
    email = _norm_email(body.get('email'))
    if body.get('consent') is not True:
        raise HTTPException(400, 'Нужно согласие на обработку почты.')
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
        u = conn.execute('SELECT id,email,credits FROM users WHERE email=?', (email,)).fetchone()
        if not u:
            cur = conn.execute('INSERT INTO users(email,created_at,consent_at,policy_version,last_login) VALUES(?,?,?,?,?)',
                               (email, now, row['consent_at'], POLICY_VERSION, now))
            u = {'id': cur.lastrowid, 'email': email, 'credits': 0}
        else:
            u = dict(u)
            conn.execute('UPDATE users SET last_login=? WHERE id=?', (now, u['id']))
        conn.execute('DELETE FROM sessions WHERE expires<?', (now,))
        token = secrets.token_urlsafe(32)
        conn.execute('INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)',
                     (hashlib.sha256(token.encode()).hexdigest(), u['id'], now + SESSION_TTL))
    secure = request.headers.get('x-forwarded-proto', request.url.scheme) == 'https'
    response.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite='lax', secure=secure, path='/')
    return {'user': _public(u)}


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


@router.post('/admin/credit')
def admin_credit(request: Request, body: dict):
    key = os.getenv('ADMIN_KEY', '').strip()
    if not key:
        raise HTTPException(404, 'Not found')
    if not hmac.compare_digest(request.headers.get('x-admin-key', '').encode(), key.encode()):
        raise HTTPException(401, 'Нужен ключ администратора.')
    email = _norm_email(body.get('email'))
    units = body.get('units')
    if not isinstance(units, int) or isinstance(units, bool) or not -10000 <= units <= 10000:
        raise HTTPException(400, 'Укажите целое число единиц.')
    with db() as conn:
        cur = conn.execute('UPDATE users SET credits=MAX(0,credits+?) WHERE email=?', (units, email))
        if cur.rowcount == 0:
            raise HTTPException(404, 'Пользователь не найден.')
        credits = conn.execute('SELECT credits FROM users WHERE email=?', (email,)).fetchone()['credits']
    return {'email': email, 'credits': credits}
