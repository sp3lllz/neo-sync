#!/usr/bin/env python3
"""End-to-end test of neo_sync.py against a mock Patchcast server (no network, temp dirs)."""
import json, os, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
STATE = {'polls': 0, 'queue': [1, 2, 3]}
EPS = {
    1: dict(id=1, feedId=10, feedUrl='x/a', guid='g1', title='Ep one: "The/Start?"', podcast='Show A', mime='audio/mpeg', size=120000, durationMs=61000, pubDate=1795000000000, played=False),
    2: dict(id=2, feedId=11, feedUrl='x/b', guid='g2', title='Video thing', podcast='Show B', mime='video/mp4', size=1000, durationMs=1000, pubDate=1795000000000, played=False),
    3: dict(id=3, feedId=10, feedUrl='x/a', guid='g3', title='Ep two', podcast='Show A', mime='audio/mpeg', size=90000, durationMs=30000, pubDate=1795100000000, played=False),
}
for e in EPS.values(): e['audioProxy'] = f"http://127.0.0.1:{{port}}/api/v1/audio/{e['id']}"; e['audioUrl'] = f"http://x/{e['id']}.mp3"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, obj=None, raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code); self.send_header('content-length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get('content-length') or 0); body = json.loads(self.rfile.read(n) or b'{}')
        if self.path.endswith('/auth/pair/start'):
            return self.send(200, dict(pairCode='secretpair', userCode='ABCD-EFGH', verifyUrl='http://x/pair', verifyUrlComplete='http://x/pair?code=ABCDEFGH', expiresIn=60, interval=1))
        if self.path.endswith('/auth/pair/poll'):
            STATE['polls'] += 1
            if STATE['polls'] < 2: return self.send(200, {'status': 'pending'})
            return self.send(200, dict(status='approved', token='TESTTOKEN', deviceId='d', user=dict(id=1, username='patch'), version='0.11.4'))
        if self.path.endswith('/episodes/played'):
            if STATE.get('fail_mark'): return self.send(500, {'error': 'boom'})
            STATE.setdefault('marked', []).extend(body['ids']); STATE['queue'] = [i for i in STATE['queue'] if i not in body['ids']]
            return self.send(200, {'rev': 1})
        self.send(404, {})
    def do_GET(self):
        if self.path.startswith('/api/v1/audio/'):
            if self.headers.get('authorization') != 'Bearer TESTTOKEN': return self.send(401, {'error': 'unauthorized'})
            i = int(self.path.rsplit('/', 1)[1]); return self.send(200, raw=bytes([i]) * EPS[i]['size'])
        if self.headers.get('authorization') != 'Bearer TESTTOKEN': return self.send(401, {'error': 'unauthorized'})
        if self.path.startswith('/api/v1/queue'):
            port = self.server.server_port
            items = []
            for i in STATE['queue']:
                e = dict(EPS[i]); e['audioProxy'] = f'/api/v1/audio/{i}'; e['played'] = i in STATE.get('played', set()); items.append(e)
            return self.send(200, {'items': items, 'hidden': 0})
        self.send(404, {})


def run(args, home):
    env = dict(os.environ, NEO_SYNC_HOME=home)
    r = subprocess.run([sys.executable, str(HERE / 'neo_sync.py')] + args, capture_output=True, text=True, env=env)
    return r.returncode, r.stdout + r.stderr


def main():
    srv = ThreadingHTTPServer(('127.0.0.1', 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{srv.server_port}'
    with tempfile.TemporaryDirectory() as t:
        home, card = os.path.join(t, 'home'), Path(t) / 'MUSIC'; card.mkdir()
        (card / 'My Own Album').mkdir(); (card / 'My Own Album' / 'keep.mp3').write_bytes(b'mine')
        # plan before pairing must fail cleanly
        rc, out = run(['plan', '--dest', str(card)], home); assert rc != 0 and 'not paired' in out, out
        rc, out = run(['pair', '--server', url], home); assert rc == 0 and 'ABCD-EFGH' in out, out
        conf = Path(home) / 'config.json'; assert oct(conf.stat().st_mode)[-3:] == '600'; assert 'secretpair' not in out and 'TESTTOKEN' not in out
        # dry run writes nothing
        rc, out = run(['plan', '--dest', str(card)], home); assert rc == 0 and 'DRY RUN' in out and 'to download: 2' in out and 'video/mp4' in out, out
        assert not (card / 'Podcasts').exists(); print('dry run ok: nothing written, video skipped')
        # apply
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert rc == 0, out
        files = sorted(str(p.relative_to(card / 'Podcasts')) for p in (card / 'Podcasts').rglob('*') if p.is_file())
        print(files)
        assert any(f.startswith('Show A/2026') and 'Ep one The Start' in f for f in files), 'FAT-unsafe chars not cleaned'
        pl = (card / 'Podcasts' / 'Up Next.m3u8').read_text(); assert pl.count('Show A/') == 2 and pl.index('Ep one') < pl.index('Ep two'), pl
        assert not any(f.endswith('.part') for f in files)
        # idempotent
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert 'to download: 0' in out, out
        # queue shrinks -> managed file removed, foreign file untouched
        STATE['queue'] = [1]
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert 'to remove: 1' in out, out
        assert not list((card / 'Podcasts').rglob('*Ep two*')); assert (card / 'My Own Album' / 'keep.mp3').read_bytes() == b'mine'
        assert 'Ep two' not in (card / 'Podcasts' / 'Up Next.m3u8').read_text()
        # an episode played on another device (still listed, played=True) is removed, nothing else is
        STATE['queue'] = [1, 3]; STATE['played'] = set()
        run(['sync', '--dest', str(card), '--apply'], home); assert list((card / 'Podcasts').rglob('*Ep two*'))
        STATE['played'] = {3}
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert 'to remove: 1' in out, out
        assert not list((card / 'Podcasts').rglob('*Ep two*')) and list((card / 'Podcasts').rglob('*Ep one*')); print('played-elsewhere removal ok')
        # time-based: files on the card 7+ days are marked played on the server, then removed (and not re-downloaded)
        STATE['queue'] = [1, 3]; STATE['played'] = set(); STATE['marked'] = []
        run(['sync', '--dest', str(card), '--apply'], home)
        sf = card / 'Podcasts' / '.patchcast-sync.json'; st = json.loads(sf.read_text())
        assert all('at' in v for v in st['files'].values()), 'download time not recorded'
        st['files']['1']['at'] = int(time.time()) - 8 * 86400; sf.write_text(json.dumps(st))
        rc, out = run(['plan', '--dest', str(card)], home); assert 'to mark played: 1' in out, out; assert STATE['marked'] == []
        STATE['fail_mark'] = True
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert rc != 0 and list((card / 'Podcasts').rglob('*Ep one*')), 'file must stay if marking fails'
        STATE['fail_mark'] = False
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert STATE['marked'] == [1], STATE['marked']
        assert not list((card / 'Podcasts').rglob('*Ep one*')) and list((card / 'Podcasts').rglob('*Ep two*'))
        rc, out = run(['sync', '--dest', str(card), '--apply'], home); assert 'to download: 0' in out and 'Ep one' not in (card / 'Podcasts' / 'Up Next.m3u8').read_text(), out
        rc, out = run(['plan', '--dest', str(card), '--played-after-days', '0'], home); assert 'to mark played: 0' in out
        print('time-based mark-played ok')
        # refuses system volume
        sysv = Path(t) / 'DAP Sys'; sysv.mkdir()
        rc, out = run(['plan', '--dest', str(sysv)], home); assert rc != 0 and 'DAP Sys' in out, out
        # revoked token
        conf.write_text(json.dumps({'server': url, 'token': 'BAD'}))
        rc, out = run(['plan', '--dest', str(card)], home); assert rc != 0 and 'rejected' in out, out
    print('ALL TESTS PASSED')


main()
