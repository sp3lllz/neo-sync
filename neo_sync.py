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


# ------------------------------------------------------------------ cover art (MP3 / ID3v2.3 + 2.4)
# The Neo draws the embedded APIC picture. Everything the CE analysis tested was a baseline JPEG, so we always hand it a
# baseline JPEG of at most ART_PX pixels (podcast covers are often 3000x3000 or progressive).
ART_PX = 400


def jpeg_info(d):
    """('baseline'|'progressive', w, h) for a JPEG, else None."""
    if d[:2] != b'\xff\xd8': return None
    i = 2
    while i + 9 < len(d):
        if d[i] != 0xFF: i += 1; continue
        m = d[i + 1]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7 or m == 0xFF: i += 2 if m != 0xFF else 1; continue
        n = int.from_bytes(d[i + 2:i + 4], 'big')
        if m in (0xC0, 0xC1, 0xC2):
            return ('progressive' if m == 0xC2 else 'baseline', int.from_bytes(d[i + 7:i + 9], 'big'), int.from_bytes(d[i + 5:i + 7], 'big'))
        i += 2 + n
    return None


def to_baseline_jpeg(data):
    """Baseline JPEG <= ART_PX from any image (uses macOS `sips`; JPEGs that already fit are kept untouched)."""
    ji = jpeg_info(data)
    if ji and ji[0] == 'baseline' and max(ji[1], ji[2]) <= ART_PX: return data
    import subprocess, tempfile
    if not shutil.which('sips'): return None
    with tempfile.TemporaryDirectory() as t:
        a, b = os.path.join(t, 'in'), os.path.join(t, 'out.jpg'); open(a, 'wb').write(data)
        args = ['sips', '-s', 'format', 'jpeg', '-s', 'formatOptions', '85']
        if not ji or max(ji[1], ji[2]) > ART_PX: args += ['-Z', str(ART_PX)]
        r = subprocess.run(args + [a, '--out', b], capture_output=True)
        if r.returncode or not os.path.exists(b): return None
        out = open(b, 'rb').read()
    ji = jpeg_info(out)
    return out if ji and ji[0] == 'baseline' and max(ji[1], ji[2]) <= ART_PX + 1 else None


def _ss(b): return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]
def _ss_enc(n): return bytes([(n >> 21) & 127, (n >> 14) & 127, (n >> 7) & 127, n & 127])


def id3_parse(head):
    """head: file prefix. -> (version, frames[(id, flags, payload)], total_tag_bytes) or None if absent/unsupported."""
    if head[:3] != b'ID3' or len(head) < 10: return None
    ver, flags, size = head[3], head[5], _ss(head[6:10])
    if ver not in (3, 4) or flags & 0x80 or flags & 0x40 or flags & 0x10: return None   # unsync / ext header / footer: leave alone
    body = head[10:10 + size]
    if len(body) < size: return None
    frames, i = [], 0
    while i + 10 <= len(body) and body[i] != 0:
        fid = body[i:i + 4].decode('latin-1'); n = _ss(body[i + 4:i + 8]) if ver == 4 else int.from_bytes(body[i + 4:i + 8], 'big')
        if i + 10 + n > len(body): return None
        frames.append((fid, body[i + 8:i + 10], body[i + 10:i + 10 + n])); i += 10 + n
    return ver, frames, 10 + size


def id3_build(ver, frames, pad=256):
    body = b''
    for fid, fl, pl in frames:
        body += fid.encode('latin-1') + (_ss_enc(len(pl)) if ver == 4 else len(pl).to_bytes(4, 'big')) + fl + pl
    body += b'\0' * pad
    return b'ID3' + bytes([ver, 0, 0]) + _ss_enc(len(body)) + body


def _text(s):
    try: return b'\0' + s.encode('latin-1')
    except UnicodeEncodeError: return b'\x01\xff\xfe' + s.encode('utf-16-le')


def apic_from_frame(pl):
    """image bytes from an APIC payload (any text encoding)."""
    enc = pl[0]; i = pl.index(b'\0', 1) + 1                       # mime
    i += 1                                                         # picture type
    if enc in (1, 2): 
        while i + 1 < len(pl) and pl[i:i + 2] != b'\0\0': i += 2
        i += 2
    else: i = pl.index(b'\0', i) + 1
    return pl[i:]


def with_art(src_path, dst_path, e, fetch):
    """Copy src -> dst with a baseline-JPEG cover embedded. Returns 'embedded' | 'server' | 'none' | 'skip:<why>'."""
    with open(src_path, 'rb') as f: head = f.read(10)
    if head[:3] == b'ID3':
        size = _ss(head[6:10])
        with open(src_path, 'rb') as f: head = f.read(10 + size)
        parsed = id3_parse(head)
        if not parsed: return 'skip:unsupported ID3 variant'
        ver, frames, off = parsed
    else:
        ver, frames, off = 4, [], 0
    img = None; how = 'none'
    for fid, fl, pl in frames:
        if fid == 'APIC':
            try: img = to_baseline_jpeg(apic_from_frame(pl))
            except Exception: img = None
            if img: how = 'embedded'; break
    if not img:
        for u in (e.get('image'), e.get('podcastImage')):
            if not u: continue
            try: raw = fetch(u)
            except Exception: continue
            img = to_baseline_jpeg(raw)
            if img: how = 'server'; break
    _copy_plain(src_path, dst_path, off, ver, frames, img, e)
    return how if img else 'none'


def _copy_plain(src_path, dst_path, off, ver, frames, img, e):
    keep = [(a, b, c) for a, b, c in frames if a != 'APIC']
    have = {a for a, _, _ in keep}
    for fid, val in (('TIT2', e.get('title')), ('TPE1', e.get('podcast')), ('TALB', e.get('podcast'))):
        if val and fid not in have: keep.append((fid, b'\0\0', _text(val)))
    if img: keep.append(('APIC', b'\0\0', b'\0image/jpeg\0\x03\0' + img))
    tag = id3_build(ver, keep)
    with open(src_path, 'rb') as fi, open(dst_path, 'wb') as fo:
        fi.seek(off); fo.write(tag); shutil.copyfileobj(fi, fo, 1 << 20)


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


def fetch_art(conf):
    def f(u):
        req = urllib.request.Request(urllib.parse.urljoin(conf['server'].rstrip('/') + '/', u), headers={'authorization': 'Bearer ' + conf['token'], 'user-agent': UA})
        with urllib.request.urlopen(req, timeout=30) as r: return r.read(15 * 1024 * 1024)
    return f


def download(conf, e, dest_file, art=True):
    """Download to a local temp file, then write the final file onto the card (with cover art for MP3). -> (bytes, art_status)."""
    import tempfile
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    part = dest_file.with_name(dest_file.name + '.part')
    req = urllib.request.Request(urllib.parse.urljoin(conf['server'].rstrip('/') + '/', e['audioProxy']), headers={'authorization': 'Bearer ' + conf['token'], 'user-agent': UA})
    fd, tmp = tempfile.mkstemp(suffix=e['_ext']); os.close(fd)
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, 'wb') as f:
            want = int(r.headers.get('content-length') or 0); got = 0
            while True:
                b = r.read(1 << 20)
                if not b: break
                f.write(b); got += len(b)
        if want and got != want: raise IOError(f'short download {got}/{want}')
        if got < 10_000: raise IOError('download suspiciously small')
        status = 'n/a'
        if art and e['_ext'] == '.mp3':
            try: status = with_art(tmp, part, e, fetch_art(conf))
            except Exception as ex: status = f'skip:{ex}'
            if status.startswith('skip') or not part.exists(): shutil.copyfile(tmp, part)
        else: shutil.copyfile(tmp, part)
        os.replace(part, dest_file); return os.path.getsize(dest_file), status
    finally:
        os.unlink(tmp) if os.path.exists(tmp) else None
        part.unlink(missing_ok=True)


def repair_art(conf, e, f):
    """Add/normalise the cover on a file already on the card (rewrites it once)."""
    part = f.with_name(f.name + '.part')
    try:
        status = with_art(str(f), str(part), e, fetch_art(conf))
        if status.startswith('skip') or not part.exists(): return status
        os.replace(part, f); return status
    finally: part.unlink(missing_ok=True)


def cmd_sync(a, apply):
    conf = load_conf(); p = make_plan(conf, a); show_plan(p, a)
    if not apply:
        print('\nDRY RUN: nothing written. Add --apply to do it.'); return
    root, state = p['root'], p['state']; root.mkdir(parents=True, exist_ok=True)
    failed = 0
    for eid, e, rp in p['download']:
        print(f'downloading {rp} ...', flush=True)
        try: n, art = download(conf, e, root / rp, art=not a.no_art)
        except Exception as ex:
            failed += 1; print(f'  FAILED: {ex}'); continue
        print(f'  cover: {art}')
        state['files'][eid] = {'path': rp, 'bytes': n, 'at': int(time.time()), 'art': art, 'guid': e.get('guid'), 'feedUrl': e.get('feedUrl')}
        (root / STATE_NAME).write_text(json.dumps(state, indent=1))
    for eid, e, pth in p['keep']:                                   # files from before cover support: add the cover once
        k = state['files'][eid]
        if a.no_art or e['_ext'] != '.mp3' or 'art' in k: continue
        print(f'adding cover to {pth} ...', flush=True)
        try: k['art'] = repair_art(conf, e, root / pth); print(f"  cover: {k['art']}")
        except Exception as ex: print(f'  cover failed: {ex}')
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
        s = sp.add_parser(n); s.add_argument('--dest', help='mounted music card; default: auto-detect the Neo card'); s.add_argument('--no-eject', action='store_true'); s.add_argument('--no-art', action='store_true', help='do not embed cover art')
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
