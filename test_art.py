#!/usr/bin/env python3
"""Unit tests for cover-art handling in neo_sync.py (needs macOS `sips`)."""
import importlib.util, os, struct, subprocess, tempfile, zlib
from pathlib import Path

spec = importlib.util.spec_from_file_location('n', str(Path(__file__).with_name('neo_sync.py')))
n = importlib.util.module_from_spec(spec); spec.loader.exec_module(n)


def png(w, h, rgb=(200, 30, 30)):
    def chunk(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    raw = b''.join(b'\0' + bytes(rgb) * w for _ in range(h))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


def sips_jpeg(data, t):
    a, b = os.path.join(t, 'a.png'), os.path.join(t, 'a.jpg'); open(a, 'wb').write(data)
    subprocess.run(['sips', '-s', 'format', 'jpeg', a, '--out', b], check=True, capture_output=True); return open(b, 'rb').read()


AUDIO = b'\xff\xfb\x90\x00' + bytes(range(256)) * 400          # stand-in for MPEG frames


def mk_mp3(path, ver, frames, flags=0):
    tag = n.id3_build(ver, frames, pad=64)
    if flags: tag = tag[:5] + bytes([flags]) + tag[6:]
    open(path, 'wb').write(tag + AUDIO)


def apic(img): return ('APIC', b'\0\0', b'\0image/jpeg\0\x03\0' + img)
def tit(s): return ('TIT2', b'\0\0', b'\0' + s.encode())


def audio_of(path):
    d = open(path, 'rb').read(); p = n.id3_parse(d[:10 + n._ss(d[6:10])]); return d[p[2]:], p


def main():
    assert n.jpeg_info(b'\xff\xd8\xff\xc2\x00\x0b\x08\x01\x00\x02\x00\x03' + b'\0' * 20)[0] == 'progressive'
    with tempfile.TemporaryDirectory() as t:
        big = sips_jpeg(png(1200, 1200), t); ji = n.jpeg_info(big); assert ji == ('baseline', 1200, 1200), ji
        small = sips_jpeg(png(300, 300), t)
        fetched = []
        def fetch(u): fetched.append(u); return png(800, 800)
        e = {'title': 'Ep', 'podcast': 'Show', 'image': '/art/x', 'podcastImage': '/art/y'}
        for ver in (3, 4):
            # 1. big embedded art is shrunk to a baseline JPEG <= 400px, other frames and audio untouched
            src, dst = os.path.join(t, 's.mp3'), os.path.join(t, 'd.mp3')
            mk_mp3(src, ver, [tit('Hello'), apic(big)])
            before = len(fetched); r = n.with_art(src, dst, e, fetch); assert r == 'embedded', r
            aud, (v, frames, _) = audio_of(dst); assert aud == AUDIO and v == ver
            ids = [f[0] for f in frames]; assert ids.count('APIC') == 1 and 'TIT2' in ids, ids
            img = n.apic_from_frame([f for f in frames if f[0] == 'APIC'][0][2]); ji = n.jpeg_info(img)
            assert ji[0] == 'baseline' and max(ji[1:]) <= 400, ji
            assert len(fetched) == before; print(f'v2.{ver}: big embedded art -> {ji}')
            # 2. small baseline art kept byte-identical
            mk_mp3(src, ver, [tit('Hello'), apic(small)]); n.with_art(src, dst, e, fetch)
            _, (_, fr, _) = audio_of(dst); assert n.apic_from_frame([f for f in fr if f[0] == 'APIC'][0][2]) == small; print(f'v2.{ver}: small art kept as is')
            # 3. no embedded art: fetched from the server (PNG) and converted; missing text frames added
            mk_mp3(src, ver, []); r = n.with_art(src, dst, e, fetch); assert r == 'server' and fetched[-1] == '/art/x', (r, fetched)
            aud, (_, fr, _) = audio_of(dst); ids = [f[0] for f in fr]; assert aud == AUDIO and {'APIC', 'TIT2', 'TALB', 'TPE1'} <= set(ids), ids
            print(f'v2.{ver}: server art used, tags filled')
        # 4. no ID3 tag at all
        src, dst = os.path.join(t, 's.mp3'), os.path.join(t, 'd.mp3'); open(src, 'wb').write(AUDIO)
        assert n.with_art(src, dst, e, fetch) == 'server'; aud, _ = audio_of(dst); assert aud == AUDIO; print('no ID3: tag prepended, audio identical')
        # 5. server image unreachable -> file still copied, no art
        def bad(u): raise OSError('x')
        mk_mp3(src, 4, [tit('Hello')]); assert n.with_art(src, dst, e, bad) == 'none'; aud, (_, fr, _) = audio_of(dst); assert aud == AUDIO and 'APIC' not in [f[0] for f in fr]
        # 6. unsupported ID3 variant (unsynchronisation flag) is left alone
        mk_mp3(src, 3, [tit('Hello'), apic(big)], flags=0x80); assert n.with_art(src, dst, e, fetch).startswith('skip'); print('unsync tag skipped safely')
        # 7. UTF-16 description in APIC parses
        pl = b'\x01image/jpeg\0\x03' + b'\xff\xfeA\0\0\0' + small; assert n.apic_from_frame(pl) == small
    print('ALL ART TESTS PASSED')


main()
