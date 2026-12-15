#!/usr/bin/env python3
# 철판공장 장부 · 공장 안 서버 (같이 보기)
# 안 쓰는 폰(터먹스)이나 공장 컴퓨터에서 돌리면, 같은 와이파이의 태블릿·폰·TV가 같은 자료를 봅니다.
# 파이썬 기본 기능만 씁니다(따로 깔 것 없음). 자료는 이 폴더의 data/ 안에만 저장되고 인터넷으로 나가지 않습니다.
#
#   python3 server.py              → 8080 포트로 켜기
#   python3 server.py 8090         → 다른 포트
#   python3 server.py --key 1234   → 비밀번호를 아는 기기만 자료를 보게 하기
#
# 역할별 권한(대표·회계팀·공장장·직원): 대표가 장부의 '설정·백업 → 권한 관리'에서 역할마다 PIN을 정하면 켜져요.
#   PIN은 data/roles.json에 소금 친 해시로만 저장돼요. 공장장·직원 기기에는 돈 자료(단가·매입가·회계)가 아예 가지 않아요.
#   대표 PIN을 잊으면 이 기기에서 data/roles.json 파일을 지우면 처음(모두 대표)으로 돌아가요.
import json, os, sys, socket, threading, time, datetime, glob, hashlib, secrets, math, copy
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
DBF = os.path.join(DATA, 'ledger.json')
ROLESF = os.path.join(DATA, 'roles.json')
ROLES = ['대표', '회계팀', '공장장', '직원']
MONEY_ROLES = {'대표', '회계팀'}          # 돈 자료를 받는 역할
CFG_MONEY = {'vat': 10, 'wage': 0, 'payDays': 60, 'accPin': ''}  # 돈 설정(못 보는 역할에는 기본값으로 바꿔 줌)
MAX_BODY = 60 * 1024 * 1024  # 사진이 많아도 60MB까지
KEEP_BACKUP_DAYS = 14

args = sys.argv[1:]
PORT, KEY = 8080, ''
i = 0
while i < len(args):
    if args[i] == '--key' and i + 1 < len(args):
        KEY = args[i + 1]; i += 2; continue
    if args[i].isdigit():
        PORT = int(args[i])
    i += 1

os.makedirs(DATA, exist_ok=True)
lock = threading.Lock()
state = {'rev': 0, 'db': None, 'raw': b'null'}
if os.path.exists(DBF):
    try:
        with open(DBF, 'rb') as f:
            saved = json.loads(f.read())
        state['rev'] = int(saved.get('rev', 0))
        state['db'] = saved.get('db')
        state['raw'] = json.dumps(state['db'], ensure_ascii=False).encode()
    except Exception as e:
        print('저장 파일을 못 읽었어요. 빈 장부로 시작합니다:', e)


roles = {'salt': '', 'pins': {}}
if os.path.exists(ROLESF):
    try:
        with open(ROLESF, encoding='utf-8') as f:
            roles = json.load(f)
    except Exception as e:
        print('권한 파일을 못 읽었어요. 권한 없이(모두 대표) 시작합니다:', e)


def pin_hash(pin):
    return hashlib.sha256((roles['salt'] + ':' + str(pin)).encode()).hexdigest()


def roles_on():
    return bool(roles.get('pins', {}).get('대표'))


def save_roles():
    tmp = ROLESF + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(roles, f, ensure_ascii=False)
    os.replace(tmp, ROLESF)


# PIN을 잘못 넣는 것이 거듭되면 그 기기를 잠깐 막음(4자리 PIN 마구 넣기 막기)
fails = {}


def num(v):
    try:
        x = float(v)
        return 0 if x != x else x
    except Exception:
        return 0


def tidy(x):
    # 자바스크립트처럼 120.0 대신 120으로 적음
    return int(x) if isinstance(x, float) and x.is_integer() else x


def js_round(x):
    return int(math.floor(x + 0.5))


def fmt(n):
    n = num(n)
    return f'{int(n):,}' if float(n).is_integer() else f'{n:,}'


def inp_key(x):
    return (x.get('t'), x.get('stockId'))


def strip_money(db):
    # 공장장·직원에게 줄 자료: 회계·단가·매입가를 빼고 돈 설정은 기본값으로
    if not isinstance(db, dict):
        return db
    d = copy.deepcopy(db)
    if 'ledger' in d: d['ledger'] = []
    if 'fixed' in d: d['fixed'] = []
    for o in d.get('orders') or []:
        if isinstance(o, dict): o.pop('price', None)
    for st in d.get('stock') or []:
        if isinstance(st, dict): st.pop('cost', None); st.pop('vendor', None)
    for j in d.get('jobs') or []:
        for x in (j.get('inputs') or []) if isinstance(j, dict) else []:
            if isinstance(x, dict): x.pop('cost', None)
    if isinstance(d.get('cfg'), dict):
        for k, v in CFG_MONEY.items():
            if k in d['cfg']: d['cfg'][k] = v
    return d


def guard_post(new, old, role):
    # 역할이 못 하는 바꾸기를 서버 자료로 되돌림. 돈 자료를 못 보는 역할은 돈 칸을 서버 것으로 다시 채움.
    old = old if isinstance(old, dict) else {}
    oldO = {o.get('id'): o for o in old.get('orders') or [] if isinstance(o, dict)}
    if role != '대표':
        # 주문 지우기는 대표만: 빠진 주문과 그 작업지시를 되살림
        have = {o.get('id') for o in new.get('orders') or [] if isinstance(o, dict)}
        haveJ = {j.get('id') for j in new.get('jobs') or [] if isinstance(j, dict)}
        for oid, o in oldO.items():
            if oid not in have:
                new.setdefault('orders', []).append(o)
                for j in old.get('jobs') or []:
                    if j.get('orderId') == oid and j.get('id') not in haveJ:
                        new.setdefault('jobs', []).append(j)
    if role in MONEY_ROLES:
        return new
    new['ledger'] = copy.deepcopy(old.get('ledger') or [])
    new['fixed'] = copy.deepcopy(old.get('fixed') or [])
    oc, nc = old.get('cfg') or {}, new.get('cfg')
    if isinstance(nc, dict):
        for k, v in CFG_MONEY.items():
            nc[k] = oc.get(k, v)
    for o in new.get('orders') or []:
        if not isinstance(o, dict): continue
        p = oldO.get(o.get('id'), {}).get('price')
        if p is None: o.pop('price', None)
        else: o['price'] = p
    oldS = {x.get('id'): x for x in old.get('stock') or [] if isinstance(x, dict)}
    for st in new.get('stock') or []:
        if not isinstance(st, dict): continue
        os_ = oldS.get(st.get('id'), {})
        for k in ('cost', 'vendor'):
            if k in os_: st[k] = os_[k]
            else: st.pop(k, None)
    oldIn = {}
    for j in old.get('jobs') or []:
        for x in j.get('inputs') or []:
            if isinstance(x, dict) and 'cost' in x: oldIn[inp_key(x)] = x['cost']
    for j in new.get('jobs') or []:
        for x in (j.get('inputs') or []) if isinstance(j, dict) else []:
            if not isinstance(x, dict): continue
            k = inp_key(x)
            if k in oldIn: x['cost'] = oldIn[k]
            else:
                c = oldS.get(x.get('stockId'), {}).get('cost')  # 새로 투입한 자재는 서버의 매입 단가로 원가를 매김
                if num(c) > 0: x['cost'] = c
                else: x.pop('cost', None)
    # 공장장이 출하하면 서버가 매출 전표를 대신 넣음(단가는 서버에만 있으니까)
    vat = num((new.get('cfg') or {}).get('vat'))
    led = new['ledger']
    for o in new.get('orders') or []:
        if not isinstance(o, dict) or not num(o.get('price')): continue
        sid = 'sale-' + str(o.get('id'))
        e = next((x for x in led if x.get('id') == sid), None)
        po = oldO.get(o.get('id'), {})
        sup = tidy(num(o.get('qty')) * num(o.get('price')))
        memo = f"{o.get('code', '')} {o.get('item', '')} {fmt(o.get('qty'))}개"
        if e is None and o.get('status') == '출하완료' and po.get('status') != '출하완료':
            led.append({'id': sid, 'd': datetime.date.today().isoformat(), 'kind': '매출', 'party': o.get('client'),
                        'memo': memo, 'sup': sup, 'vat': js_round(sup * vat / 100), 'tax': False, 'how': '',
                        'ref': o.get('id'), 'auto': 1})
        elif e is not None and not e.get('tax') and any(o.get(k) != po.get(k) for k in ('qty', 'client', 'item', 'code')):
            e.update({'party': o.get('client'), 'memo': memo, 'sup': sup, 'vat': js_round(sup * vat / 100)})
    return new


def write_file():
    tmp = DBF + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(json.dumps({'rev': state['rev'], 'db': state['db']}, ensure_ascii=False).encode())
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, DBF)
    # 하루에 한 번 백업, 14일 지난 백업은 지움
    day = datetime.date.today().isoformat()
    bk = os.path.join(DATA, f'backup-{day}.json')
    if not os.path.exists(bk):
        with open(bk, 'wb') as f:
            f.write(json.dumps({'rev': state['rev'], 'db': state['db']}, ensure_ascii=False).encode())
        old = sorted(glob.glob(os.path.join(DATA, 'backup-*.json')))[:-KEEP_BACKUP_DAYS]
        for p in old:
            try: os.remove(p)
            except OSError: pass


class H(BaseHTTPRequestHandler):
    server_version = 'SteelLedger/1'

    def log_message(self, fmt, *a):
        pass  # 매번 찍으면 폰 화면이 지저분해서 끔

    def send(self, code, body, ctype='application/json; charset=utf-8'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def ok_key(self):
        return not KEY or self.headers.get('X-Key', '') == KEY

    def who(self):
        # 이 기기의 역할. 권한이 꺼져 있으면 모두 대표. None이면 PIN이 없거나 틀림.
        if not roles_on():
            return '대표'
        ip = self.client_address[0]
        n, until = fails.get(ip, (0, 0))
        if until > time.time():
            return None
        pin = self.headers.get('X-Pin', '')
        if pin:
            h = pin_hash(pin)
            for r, ph in roles.get('pins', {}).items():
                if ph and secrets.compare_digest(ph, h):
                    fails.pop(ip, None)
                    return r
            n += 1
            fails[ip] = (n, time.time() + 60 if n >= 5 else 0)
        return None

    def gate(self):
        # 비밀번호·PIN을 확인하고 역할을 돌려줌. 막히면 401을 보내고 None.
        if not self.ok_key():
            self.send(401, {'need_key': True}); return None
        r = self.who()
        if r is None:
            ip = self.client_address[0]
            wait = fails.get(ip, (0, 0))[1] > time.time()
            self.send(401, {'need_pin': True, 'wait': wait}); return None
        return r

    def do_GET(self):
        path = self.path.split('?')[0]
        if path in ('/', '/index.html'):
            with open(os.path.join(HERE, 'index.html'), 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/api/db':
            role = self.gate()
            if role is None:
                return
            q = self.path.split('?', 1)[1] if '?' in self.path else ''
            since = dict(p.split('=', 1) for p in q.split('&') if '=' in p).get('since')
            with lock:
                rev, raw, db = state['rev'], state['raw'], state['db']
            if since is not None and since == str(rev):
                return self.send(200, {'rev': rev, 'same': True, 'role': role})
            if role not in MONEY_ROLES:
                raw = json.dumps(strip_money(db), ensure_ascii=False).encode()
            body = b'{"rev":' + str(rev).encode() + b',"role":' + json.dumps(role, ensure_ascii=False).encode() + b',"db":' + raw + b'}'
            return self.send(200, body)
        if path == '/api/ping':
            return self.send(200, {'ok': True, 'key': bool(KEY), 'roles': roles_on()})
        self.send(404, {'error': 'none'})

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/api/roles':
            return self.set_roles()
        if path != '/api/db':
            return self.send(404, {'error': 'none'})
        role = self.gate()
        if role is None:
            return
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send(413, {'error': 'too big'})
        try:
            msg = json.loads(self.rfile.read(n))
            base, db = int(msg.get('base', -1)), msg['db']
            if not isinstance(db, dict):
                raise ValueError
        except Exception:
            return self.send(400, {'error': 'bad'})
        with lock:
            if base != state['rev']:
                # 그사이 다른 기기가 먼저 바꿈 → 지금 서버 자료를 돌려주면 기기가 합쳐서 다시 보냄
                raw = state['raw'] if role in MONEY_ROLES else json.dumps(strip_money(state['db']), ensure_ascii=False).encode()
                body = b'{"conflict":true,"rev":' + str(state['rev']).encode() + b',"db":' + raw + b'}'
                return self.send(409, body)
            if role != '대표':
                db = guard_post(db, state['db'], role)
            state['rev'] += 1
            state['db'] = db
            state['raw'] = json.dumps(db, ensure_ascii=False).encode()
            write_file()
            rev = state['rev']
        self.send(200, {'ok': True, 'rev': rev, 'role': role})

    def set_roles(self):
        # 역할별 PIN 정하기. 처음(권한 꺼짐)엔 누구나 대표 PIN부터 정하고, 그 뒤엔 대표만 바꿀 수 있음.
        if not self.ok_key():
            return self.send(401, {'need_key': True})
        if roles_on():
            r = self.who()
            if r != '대표':
                return self.send(403, {'error': '대표만 권한을 바꿀 수 있어요'})
        n = int(self.headers.get('Content-Length') or 0)
        try:
            pins = json.loads(self.rfile.read(n))['pins']
            assert isinstance(pins, dict)
        except Exception:
            return self.send(400, {'error': 'bad'})
        with lock:
            if not roles.get('salt'):
                roles['salt'] = secrets.token_hex(16)
            cur = dict(roles.get('pins', {}))
            for r in ROLES:
                v = str(pins.get(r, '') or '').strip()
                if v == '':
                    continue            # 비우면 그대로
                if v == '0':
                    if r == '대표':
                        return self.send(400, {'error': '대표 PIN은 끌 수 없어요'})
                    cur.pop(r, None); continue
                if not v.isdigit() or not 4 <= len(v) <= 8:
                    return self.send(400, {'error': f'{r} PIN은 숫자 4~8자리로 넣어 주세요'})
                cur[r] = pin_hash(v)
            if not cur.get('대표'):
                return self.send(400, {'error': '대표 PIN을 먼저 정해 주세요'})
            if len(set(cur.values())) != len(cur):
                return self.send(400, {'error': '역할마다 다른 PIN을 넣어 주세요'})
            roles['pins'] = cur
            save_roles()
        self.send(200, {'ok': True, 'set': [r for r in ROLES if r in cur]})


def my_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))  # 실제로 보내지는 않음, 와이파이 주소만 알아냄
        ips.add(s.getsockname()[0]); s.close()
    except Exception:
        pass
    return [ip for ip in ips if not ip.startswith('127.')]


if __name__ == '__main__':
    srv = ThreadingHTTPServer(('0.0.0.0', PORT), H)
    print('=' * 46)
    print(' 철판공장 장부 · 공장 서버가 켜졌어요')
    for ip in my_ips() or ['(와이파이 주소를 못 찾음)']:
        print(f'  태블릿·폰·TV 주소창에:  http://{ip}:{PORT}')
        print(f'  TV 현황판은:            http://{ip}:{PORT}/?tv')
    print(f' 자료 저장 위치: {DATA}')
    if KEY:
        print(' 비밀번호가 걸려 있어요. 처음 여는 기기에서 한 번 넣으면 돼요.')
    if roles_on():
        print(' 역할별 권한이 켜져 있어요: ' + ', '.join(r for r in ROLES if r in roles['pins']))
    print(' 끄려면 Ctrl+C')
    print('=' * 46)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n껐어요.')
