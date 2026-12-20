"""Оплата через Robokassa для WOS VoC.

Подключение в app.py (уже добавлено): app.include_router(payments.router)

Переменные окружения:
  ROBOKASSA_LOGIN  идентификатор магазина (MerchantLogin)
  ROBOKASSA_PASS1  пароль #1 (подпись ссылки на оплату)
  ROBOKASSA_PASS2  пароль #2 (проверка уведомления ResultURL)
  ROBOKASSA_TEST   1 = тестовый режим (IsTest=1; нужны тестовые пароли), 0 = боевой
  ROBOKASSA_HASH   алгоритм из технических настроек магазина: md5 (по умолчанию), sha256, sha512...

В кабинете Robokassa укажите:
  ResultURL  https://ВАШ-ДОМЕН/api/pay/robokassa/result  (метод POST или GET, как в настройках)
  SuccessURL https://ВАШ-ДОМЕН/api/pay/success
  FailURL    https://ВАШ-ДОМЕН/api/pay/fail
"""
import hashlib, hmac, os, re, sqlite3, threading, time, urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Header
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

router = APIRouter(prefix='/api/pay')

DATA_DIR = Path(os.getenv('DATA_DIR') or (Path(__file__).parent / 'data'))
PAY_DB = DATA_DIR / 'payments.sqlite3'
PAY_URL = 'https://auth.robokassa.ru/Merchant/Index.aspx'

# Те же планы и цены, что на сайте (index.html, массив PLANS). Меняйте в обоих местах.
PLANS = {
    1: {'title': 'Один разбор', 'price': 1500, 'units': 1, 'sub_days': 0},
    2: {'title': 'Пакет 10 разборов', 'price': 10000, 'units': 10, 'sub_days': 0},
    3: {'title': 'Максимум: 10 разборов и подписка на 30 дней', 'price': 12000, 'units': 10, 'sub_days': 30},
}

_lock = threading.Lock()
_hits = {}
PER_HOUR = 10


def _cfg():
    login = os.getenv('ROBOKASSA_LOGIN', '').strip()
    p1 = os.getenv('ROBOKASSA_PASS1', '').strip()
    p2 = os.getenv('ROBOKASSA_PASS2', '').strip()
    return login, p1, p2


def _hash(s):
    algo = os.getenv('ROBOKASSA_HASH', 'md5').strip().lower()
    if algo not in ('md5', 'sha1', 'sha256', 'sha384', 'sha512'):
        algo = 'md5'
    return hashlib.new(algo, s.encode('utf-8')).hexdigest()


@contextmanager
def _db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(PAY_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS payments(
        inv_id INTEGER PRIMARY KEY AUTOINCREMENT,
        plan INTEGER NOT NULL, amount TEXT NOT NULL,
        email TEXT NOT NULL, name TEXT, telegram TEXT,
        status TEXT NOT NULL DEFAULT 'new',      -- new | paid
        credited INTEGER NOT NULL DEFAULT 0,     -- 1 = единицы зачислены на аккаунт
        created_at INTEGER NOT NULL, paid_at INTEGER)""")
    try:
        conn.execute('ALTER TABLE payments ADD COLUMN account TEXT')
    except sqlite3.OperationalError:
        pass
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class PayIn(BaseModel):
    plan: int
    name: str
    email: str
    telegram: Optional[str] = ''
    consent: bool = False


@router.post('/create')
def create(body: PayIn, request: Request, x_forwarded_for: str = Header(default='')):
    login, p1, _ = _cfg()
    if not login or not p1:
        # сайт покажет запасной вариант (заявка в Telegram)
        raise HTTPException(503, 'Приём оплаты ещё не настроен.')
    plan = PLANS.get(body.plan)
    if not plan:
        raise HTTPException(400, 'Неизвестный план.')
    name = body.name.strip()[:80]
    email = body.email.strip().lower()[:254]
    tg = (body.telegram or '').strip()[:64]
    if len(name) < 2:
        raise HTTPException(400, 'Укажите имя.')
    if not re.match(r'^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,}$', email):
        raise HTTPException(400, 'Проверьте почту.')
    if not body.consent:
        raise HTTPException(400, 'Нужно согласие с офертой и политикой.')
    ip = x_forwarded_for.split(',')[0].strip() if x_forwarded_for else 'anon'
    now = time.time()
    with _lock:
        h = [t for t in _hits.get(ip, []) if now - t < 3600]
        if len(h) >= PER_HOUR:
            raise HTTPException(429, 'Слишком много попыток оплаты. Попробуйте позже.')
        h.append(now)
        _hits[ip] = h
    out_sum = '%.2f' % plan['price']
    account = ''
    try:
        import accounts
        u = accounts.get_user(request)
        account = u['email'] if u else ''
    except Exception:
        pass
    with _db() as conn:
        cur = conn.execute('INSERT INTO payments(plan, amount, email, name, telegram, created_at, account) VALUES(?,?,?,?,?,?,?)',
                           (body.plan, out_sum, email, name, tg, int(now), account))
        inv_id = cur.lastrowid
    sig = _hash(f'{login}:{out_sum}:{inv_id}:{p1}')
    params = {'MerchantLogin': login, 'OutSum': out_sum, 'InvId': inv_id,
              'Description': ('WOS VoC: ' + plan['title'])[:100], 'Email': email,
              'Culture': 'ru', 'SignatureValue': sig}
    if os.getenv('ROBOKASSA_TEST', '0').strip() == '1':
        params['IsTest'] = 1
    return {'url': PAY_URL + '?' + urllib.parse.urlencode(params), 'inv_id': inv_id}


def credit_order(order):
    """Зачисляет единицы и подписку на аккаунт: сначала на тот, из-под которого создан платёж,
    иначе на аккаунт с почтой плательщика. Возвращает True, если зачисление выполнено."""
    import accounts
    for ident in (order.get('account'), order.get('email')):
        if ident and accounts.add_credit(ident, order['units'], order.get('sub_days', 0)):
            return True
    return False


def pending_credits():
    with _db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM payments WHERE status='paid' AND credited=0 ORDER BY inv_id")]


async def _params(request: Request):
    p = dict(request.query_params)
    if request.method == 'POST':
        try:
            form = await request.form()
            p.update({k: str(v) for k, v in form.items()})
        except Exception:
            pass
    return p


@router.api_route('/robokassa/result', methods=['GET', 'POST'])
async def result(request: Request):
    _, _, p2 = _cfg()
    if not p2:
        raise HTTPException(503, 'Не настроено.')
    p = await _params(request)
    out_sum = p.get('OutSum', '')
    inv = p.get('InvId') or p.get('InvID') or ''
    got = (p.get('SignatureValue') or '').lower()
    if not inv.isdigit() or not out_sum or not got:
        raise HTTPException(400, 'bad request')
    # Shp_* в нашем платеже не используются, поэтому подпись: OutSum:InvId:Пароль#2
    expected = _hash(f'{out_sum}:{inv}:{p2}').lower()
    if not hmac.compare_digest(got, expected):
        raise HTTPException(400, 'bad signature')
    with _db() as conn:
        row = conn.execute('SELECT * FROM payments WHERE inv_id=?', (int(inv),)).fetchone()
        if not row:
            raise HTTPException(404, 'unknown invoice')
        try:
            same = abs(float(out_sum) - float(row['amount'])) < 0.005
        except ValueError:
            same = False
        if not same:
            raise HTTPException(400, 'amount mismatch')
        if row['status'] != 'paid':
            conn.execute("UPDATE payments SET status='paid', paid_at=? WHERE inv_id=? AND status!='paid'", (int(time.time()), int(inv)))
        order = dict(row)
        order.update(PLANS[row['plan']], status='paid')
        if not row['credited']:
            try:
                if credit_order(order):
                    conn.execute('UPDATE payments SET credited=1 WHERE inv_id=?', (int(inv),))
            except Exception as exc:
                print('credit failed for invoice', inv, repr(exc))
    return PlainTextResponse(f'OK{inv}')


@router.get('/my')
def my_payments(request: Request):
    """Платежи текущего аккаунта (для панели «Оплата»). Заодно доначисляет оплаченные, но не зачисленные заказы."""
    try:
        import accounts
        u = accounts.get_user(request)
    except Exception:
        u = None
    if not u:
        raise HTTPException(401, 'Войдите в аккаунт.')
    me = u['email']
    with _db() as conn:
        rows = conn.execute('SELECT * FROM payments WHERE account=? OR (email=? AND COALESCE(account,\'\')=\'\') ORDER BY inv_id DESC LIMIT 100', (me, me)).fetchall()
        for r in rows:
            if r['status'] == 'paid' and not r['credited']:
                if conn.execute('UPDATE payments SET credited=1 WHERE inv_id=? AND credited=0', (r['inv_id'],)).rowcount == 1:
                    order = dict(r)
                    order.update(PLANS[r['plan']])
                    ok = False
                    try:
                        ok = credit_order(order)
                    except Exception as exc:
                        print('credit failed for invoice', r['inv_id'], repr(exc))
                    if not ok:
                        conn.execute('UPDATE payments SET credited=0 WHERE inv_id=?', (r['inv_id'],))
        rows = conn.execute('SELECT * FROM payments WHERE account=? OR (email=? AND COALESCE(account,\'\')=\'\') ORDER BY inv_id DESC LIMIT 100', (me, me)).fetchall()
    return {'items': [{'inv_id': r['inv_id'], 'title': PLANS.get(r['plan'], {}).get('title', ''), 'amount': r['amount'],
                       'status': r['status'], 'credited': bool(r['credited']), 'created_at': r['created_at'],
                       'paid_at': r['paid_at'], 'email': r['email']} for r in rows]}


def _page(title, text):
    return HTMLResponse(f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title></head>'
                        f'<body style="font:16px/1.6 system-ui;max-width:560px;margin:15vh auto;padding:0 20px"><h1 style="font-weight:500">{title}</h1><p>{text}</p>'
                        f'<p><a href="/static/wostech.html#pay">Вернуться в панель</a></p></body></html>')


@router.get('/success')
def success():
    return _page('Оплата получена', 'Спасибо! Единицы появятся на аккаунте с указанной почтой после подтверждения платежа. Чек придёт на почту.')


@router.get('/fail')
def fail():
    return _page('Оплата не завершена', 'Платёж не прошёл или был отменён. Деньги не списаны. Попробуйте ещё раз.')
