#!/usr/bin/env python3
# 철판공장 장부 · 공장 안 서버 (같이 보기)
# 안 쓰는 폰(터먹스)이나 공장 컴퓨터에서 돌리면, 같은 와이파이의 태블릿·폰·TV가 같은 자료를 봅니다.
# 파이썬 기본 기능만 씁니다(따로 깔 것 없음). 자료는 이 폴더의 data/ 안에만 저장되고 인터넷으로 나가지 않습니다.
#
#   python3 server.py              → 8080 포트로 켜기
#   python3 server.py 8090         → 다른 포트
#   python3 server.py --key 1234   → 비밀번호를 아는 기기만 자료를 보게 하기
import json, os, sys, socket, threading, time, datetime, glob
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
DBF = os.path.join(DATA, 'ledger.json')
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

    def do_GET(self):
        path = self.path.split('?')[0]
        if path in ('/', '/index.html'):
            with open(os.path.join(HERE, 'index.html'), 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/api/db':
            if not self.ok_key():
                return self.send(401, {'need_key': True})
            q = self.path.split('?', 1)[1] if '?' in self.path else ''
            since = dict(p.split('=', 1) for p in q.split('&') if '=' in p).get('since')
            with lock:
                rev, raw = state['rev'], state['raw']
            if since is not None and since == str(rev):
                return self.send(200, {'rev': rev, 'same': True})
            body = b'{"rev":' + str(rev).encode() + b',"db":' + raw + b'}'
            return self.send(200, body)
        if path == '/api/ping':
            return self.send(200, {'ok': True, 'key': bool(KEY)})
        self.send(404, {'error': 'none'})

    def do_POST(self):
        if self.path.split('?')[0] != '/api/db':
            return self.send(404, {'error': 'none'})
        if not self.ok_key():
            return self.send(401, {'need_key': True})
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
                body = b'{"conflict":true,"rev":' + str(state['rev']).encode() + b',"db":' + state['raw'] + b'}'
                return self.send(409, body)
            state['rev'] += 1
            state['db'] = db
            state['raw'] = json.dumps(db, ensure_ascii=False).encode()
            write_file()
            rev = state['rev']
        self.send(200, {'ok': True, 'rev': rev})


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
    print(' 끄려면 Ctrl+C')
    print('=' * 46)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n껐어요.')
