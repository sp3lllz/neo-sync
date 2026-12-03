#!/usr/bin/env python3
"""neo-sync: copy Up Next (and optionally new) episodes from a Patchcast server to a Fosi DAP Neo's card.

Python 3.8+, standard library only. One-way sync: server -> card. Use --dry-run to preview.

  neo-sync pair --server https://pod.example.com   # one-time: approve the shown code in a browser
  neo-sync                                         # plug the Neo in (USB Data Copy) and run: syncs, then ejects
  neo-sync --dry-run                               # show what would change, write nothing
  neo-sync --dest "/Volumes/MUSIC"                 # use a specific card instead of auto-detecting the Neo

Only files this tool created (listed in Podcasts/.patchcast-sync.json) are ever deleted.
"""
import argparse, json, os, platform, re, shutil, socket, sys, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

CONF_DIR = Path(os.environ.get('NEO_SYNC_HOME', Path.home() / '.config' / 'neo-sync'))
CONF = CONF_DIR / 'config.json'
FOLDER = 'Podcasts'
STATE_NAME = '.patchcast-sync.json'
PLAYLIST = 'Up Next.m3u8'
# Formats the Neo plays (stock: MP3 FLAC WAV M4A APE DSD; CE adds Opus, better Vorbis).
EXT_BY_MIME = {'audio/mpeg': '.mp3', 'audio/mp3': '.mp3', 'audio/mp4': '.m4a', 'audio/x-m4a': '.m4a', 'audio/aac': '.m4a',
               'audio/ogg': '.ogg', 'audio/opus': '.opus', 'audio/flac': '.flac', 'audio/x-flac': '.flac',
               'audio/wav': '.wav', 'audio/x-wav': '.wav'}
OK_EXT = {'.mp3', '.m4a', '.ogg', '.opus', '.flac', '.wav'}
FAT_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
UA = 'neo-sync/0.1 (+Fosi DAP Neo)'


# ------------------------------------------------------------------ helpers
def die(msg, code=1):
    print('error:', msg, file=sys.stderr); sys.exit(code)


def clean(name, limit):
    """FAT-safe, NFC, no trailing dots/spaces, limited length."""
    s = unicodedata.normalize('NFC', FAT_BAD.sub(' ', name or '')).strip().strip('.')
    s = re.sub(r'\s+', ' ', s)
    return (s[:limit].rstrip(' .') or 'untitled')


def load_conf():
    if not CONF.exists():
        die('not paired yet: run  neo_sync.py pair --server URL')
    return json.loads(CONF.read_text())


def save_conf(c):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps(c, indent=1)); os.chmod(CONF, 0o600)


def api(conf, method, path, body=None, auth=True, timeout=30):
    url = conf['server'].rstrip('/') + '/api/v1' + path
    data = json.dumps(body).encode() if body is not None else None
    h = {'user-agent': UA, 'accept': 'application/json'}
    if data is not None: h['content-type'] = 'application/json'
    if auth: h['authorization'] = 'Bearer ' + conf['token']
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as e:
        try: j = json.loads(e.read())
        except Exception: j = {}
        if e.code == 401: die('server rejected the saved sign-in (revoked?). Run pair again.')
        raise ApiError(e.code, j.get('error', ''), j.get('message', str(e)))


class ApiError(Exception):
    def __init__(self, status, code, message): super().__init__(message); self.status, self.code = status, code


# ------------------------------------------------------------------ pair
def cmd_pair(a):
    conf = {'server': a.server.rstrip('/')}
    s = api(conf, 'POST', '/auth/pair/start', {'deviceName': a.name or f'Neo sync ({socket.gethostname()})'}, auth=False)
    print(f"\nOpen  {s['verifyUrl']}\nand enter the code:  {s['userCode']}\n(or open {s['verifyUrlComplete']})\n"
          f"Waiting for approval (up to {s['expiresIn']//60} min)...", flush=True)
    deadline = time.time() + s['expiresIn']; interval = max(3, int(s.get('interval', 5)))
    while time.time() < deadline:
        time.sleep(interval)
        try: r = api(conf, 'POST', '/auth/pair/poll', {'pairCode': s['pairCode']}, auth=False)
        except ApiError as e:
            if e.code == 'slow_down': interval += 3; continue
            die(f'pairing failed: {e.code or e.status}')
        if r.get('status') == 'approved':
            conf['token'] = r['token']; save_conf(conf)
            print(f"Paired as {r['user'].get('username')}. Saved to {CONF} (private, mode 600)."); return
    die('pairing code expired; run pair again')


# ------------------------------------------------------------------ selection
def pick_episodes(conf, a):
    items = [e for e in api(conf, 'GET', '/queue')['items'] if not e.get('played')]
    if a.include_new_days:
        have = {e['id'] for e in items}
        new = api(conf, 'GET', f'/new?days={a.include_new_days}')['episodes']
        # newest first per show, capped per show, after the queue
        per = {}
        for e in new:
            if e['id'] in have or e.get('played'): continue
            if per.get(e['feedId'], 0) >= a.per_show: continue
            per[e['feedId']] = per.get(e['feedId'], 0) + 1; items.append(e)
    out = []
    for e in items:
        mime = (e.get('mime') or '').split(';')[0].strip().lower()
        ext = EXT_BY_MIME.get(mime)
        if not ext and not mime.startswith('video/'):          # unknown audio mime: trust the URL's extension
            ext = Path(urllib.parse.urlparse(e.get('audioUrl') or '').path).suffix.lower()
        if ext not in OK_EXT:
            print(f"  skip (format {e.get('mime') or ext or '?'} not playable on the Neo): {e['podcast']} - {e['title']}"); continue
        e['_ext'] = ext; out.append(e)
    return out[:a.max_episodes]


def rel_path(e):
    date = time.strftime('%Y-%m-%d', time.gmtime((e.get('pubDate') or 0) / 1000)) if e.get('pubDate') else '0000-00-00'
    show = clean(e['podcast'], 40)
    return f"{show}/{date} {clean(e['title'], 70)}{e['_ext']}"


# ------------------------------------------------------------------ plan / sync
def _neo_name(info, whole):
    return ' '.join(str(d.get(k, '')) for d in (info, whole) for k in ('MediaName', 'DeviceModel', 'IORegistryEntryName'))


def pick_card(vols):
    """vols: [(path, volume_info, whole_disk_info)] from `diskutil info -plist`. Returns (card or None, notes)."""
    cands, notes = [], []
    for path, info, whole in vols:
        size = max(info.get('TotalSize', 0) or 0, info.get('VolumeSize', 0) or 0)
        if info.get('Internal') or info.get('VirtualOrPhysical') == 'Virtual': notes.append(f'{path}: skipped (internal/virtual)'); continue
        if path.name == 'DAP Sys' or size < 1_000_000_000: notes.append(f'{path}: skipped (system volume / too small)'); continue
        cands.append((path, 'neo' in _neo_name(info, whole).lower()))
    neo = [p for p, n in cands if n]
    if len(neo) == 1: return neo[0], notes
    if len(neo) > 1: return None, notes + ['several Neo volumes: ' + ', '.join(map(str, neo))]
    if len(cands) == 1: notes.append(f'{cands[0][0]}: only external volume, assuming it is the Neo card'); return cands[0][0], notes
    return None, notes + [f'{p}: external but not recognised as the Neo' for p, _ in cands]


def find_neo_card():
    """macOS: the Neo shows two USB disks (DAP Sys + your card). Identify by the whole disk's media name ('Audio DSP Neo')."""
    import plistlib, subprocess
    if sys.platform != 'darwin': die('auto-detect is macOS only; pass --dest /path/to/card')
    def info(x):
        try: return plistlib.loads(subprocess.run(['diskutil', 'info', '-plist', str(x)], capture_output=True, check=True).stdout)
        except Exception: return {}
    vols = []
    for v in sorted(Path('/Volumes').iterdir()):
        i = info(v)
        if not i: continue
        w = info('/dev/' + i['ParentWholeDisk']) if i.get('ParentWholeDisk') else {}
        vols.append((v, i, w))
    card, notes = pick_card(vols)
    if not card:
        for n in notes: print('  ', n)
        die('Neo card not found. Plug the Neo in with the card inserted and choose USB Data Copy, then try again (or use --dest "/Volumes/NAME").')
    for n in notes: print('  ', n)
    print(f'Neo card: {card}'); return card


def dest_root(a):
    if not a.dest: a.dest = str(find_neo_card()); a.auto = True
    d = Path(a.dest)
    if not d.is_dir(): die(f'destination {d} not found (is the card mounted?)')
    if 'DAP Sys' in d.name: die('refusing DAP Sys (system volume); use the music card')
    return d / FOLDER


def make_plan(conf, a):
    root = dest_root(a)
    state_f = root / STATE_NAME
    state = json.loads(state_f.read_text()) if state_f.exists() else {'files': {}}
    want = pick_episodes(conf, a)
    now = time.time(); limit = a.played_after_days * 86400
    expire = []     # on the card for too long: mark played on the server, then remove
    for e in list(want):
        k = state['files'].get(str(e['id']))
        if k and limit > 0:
            f = root / k['path']
            at = k.get('at') or (f.stat().st_mtime if f.exists() else now)
            if now - at >= limit: expire.append((str(e['id']), k['path'])); want.remove(e)
    wanted = {str(e['id']): e for e in want}
    plan = {'download': [], 'keep': [], 'delete': [], 'expire': expire, 'want': want, 'root': root, 'state': state}
    for eid, e in wanted.items():
        rp = rel_path(e)
        known = state['files'].get(eid)
        if known and (root / known['path']).exists(): plan['keep'].append((eid, e, known['path']))
        else: plan['download'].append((eid, e, rp))
    gone = {x[0] for x in expire}
    for eid, k in state['files'].items():
        if eid not in wanted and eid not in gone: plan['delete'].append((eid, k['path']))
    return plan


def show_plan(p, a):
    mb = lambda e: (e.get('size') or 0) / 1e6
    print(f"\nTarget: {p['root']}")
    print(f"Wanted episodes: {len(p['want'])}  | already on card: {len(p['keep'])}  | to download: {len(p['download'])}  | to remove: {len(p['delete'])}  | to mark played: {len(p['expire'])}")
    for _, e, rp in p['download']: print(f"  + {rp}  ({mb(e):.0f} MB)")
    for _, pth in p['delete']: print(f"  - {pth}  (managed by neo-sync; played elsewhere or no longer in Up Next)")
    for _, pth in p['expire']: print(f"  * {pth}  (on the card {a.played_after_days}+ days: mark played on the server, then remove)")
    total = sum(mb(e) for _, e, _ in p['download'])
    free = shutil.disk_usage(p['root'].parent).free / 1e6
    print(f"Download size ~{total:.0f} MB, free on card {free:.0f} MB")
    if total * 1e6 > shutil.disk_usage(p['root'].parent).free - 100e6:
        die('not enough free space on the card (keeping 100 MB spare)')


def download(conf, e, dest_file):
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part = dest_file.with_name(dest_file.name + '.part')
    req = urllib.request.Request(urllib.parse.urljoin(conf['server'].rstrip('/') + '/', e['audioProxy']), headers={'authorization': 'Bearer ' + conf['token'], 'user-agent': UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, 'wb') as f:
        want = int(r.headers.get('content-length') or 0); got = 0
        while True:
            b = r.read(1 << 20)
            if not b: break
            f.write(b); got += len(b)
    if want and got != want:
        part.unlink(missing_ok=True); raise IOError(f'short download {got}/{want}')
    if got < 10_000:
        part.unlink(missing_ok=True); raise IOError('download suspiciously small')
    os.replace(part, dest_file); return got


def cmd_sync(a, apply):
    conf = load_conf(); p = make_plan(conf, a); show_plan(p, a)
    if not apply:
        print('\nDRY RUN: nothing written. Add --apply to do it.'); return
    root, state = p['root'], p['state']; root.mkdir(parents=True, exist_ok=True)
    failed = 0
    for eid, e, rp in p['download']:
        print(f'downloading {rp} ...', flush=True)
        try: n = download(conf, e, root / rp)
        except Exception as ex:
            failed += 1; print(f'  FAILED: {ex}'); continue
        state['files'][eid] = {'path': rp, 'bytes': n, 'at': int(time.time()), 'guid': e.get('guid'), 'feedUrl': e.get('feedUrl')}
        (root / STATE_NAME).write_text(json.dumps(state, indent=1))
    if p['expire']:
        try:
            api(conf, 'POST', '/episodes/played', {'ids': [int(i) for i, _ in p['expire']], 'played': True})
            p['delete'] += p['expire']; print(f"marked {len(p['expire'])} episode(s) as played on the server")
        except Exception as ex:
            failed += 1; print(f'  could not mark played on the server ({ex}); keeping those files for now')
    for eid, pth in p['delete']:
        f = root / pth
        if f.exists() and f.resolve().is_relative_to(root.resolve()): f.unlink()
        state['files'].pop(eid, None)
        try: f.parent.rmdir()          # only removes the show folder if it is now empty
        except OSError: pass
    # playlist in queue order, only files that exist
    lines = ['#EXTM3U']
    for e in p['want']:
        k = state['files'].get(str(e['id']))
        if k and (root / k['path']).exists():
            lines.append(f"#EXTINF:{int((e.get('durationMs') or 0)/1000)},{e['podcast']} - {e['title']}")
            lines.append(k['path'])
    (root / PLAYLIST).write_text('\n'.join(lines) + '\n', encoding='utf-8')
    (root / STATE_NAME).write_text(json.dumps(state, indent=1))
    print(f"\nDone. {len(p['download'])-failed} downloaded, {failed} failed, {len(p['delete'])} removed ({len(p['expire'])} of them marked played). Playlist: {root/PLAYLIST}")
    print('On the Neo: refresh the library (Settings) so it sees the new files, then play "Up Next.m3u8" (CE firmware) or browse Podcasts/.')
    if getattr(a, 'auto', False) and not a.no_eject and sys.platform == 'darwin':
        import subprocess; os.chdir(Path.home())
        for v in sorted(Path('/Volumes').iterdir()):
            if v.name == 'DAP Sys' or str(v) == a.dest:
                subprocess.run(['diskutil', 'eject', str(v)], capture_output=True)
        print('Ejected the Neo. Unplug it, then refresh the library on the device.')
    if failed: sys.exit(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest='cmd', required=True)
    s = sp.add_parser('pair'); s.add_argument('--server', required=True); s.add_argument('--name')
    for n in ('plan', 'sync'):
        s = sp.add_parser(n); s.add_argument('--dest', help='mounted music card; default: auto-detect the Neo card'); s.add_argument('--no-eject', action='store_true')
        s.add_argument('--max-episodes', type=int, default=20); s.add_argument('--include-new-days', type=int, default=0,
            help='also add unplayed episodes from the last N days (after Up Next)'); s.add_argument('--per-show', type=int, default=2)
        s.add_argument('--played-after-days', type=int, default=7, help='mark episodes played (and remove) after N days on the card; 0 = never')
        if n == 'sync': s.add_argument('--apply', action='store_true')
    argv = sys.argv[1:]
    if not argv or argv[0] not in ('pair', 'plan', 'sync', '-h', '--help'):      # bare `neo-sync ...` = sync + apply
        argv = (['plan'] if '--dry-run' in argv else ['sync', '--apply']) + [x for x in argv if x != '--dry-run']
    a = ap.parse_args(argv)
    if a.cmd == 'pair': cmd_pair(a)
    elif a.cmd == 'plan': cmd_sync(a, False)
    else: cmd_sync(a, a.apply)


if __name__ == '__main__':
    main()
