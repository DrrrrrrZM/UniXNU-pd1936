#!/usr/bin/env python3
"""Shrink a valid grown PD1936 Data seed back to 2 GiB (logical == 0x80000000).

Why: NativeRamBlock takes the read-only `isBig` path when logical > 2 GiB
(logical > 0x80000000ULL) and only allows volatile writes for logical <= 2 GiB
(sparse.pages path).  The official grow tool insists on --gib >= 3, so grow to 3 GiB,
then resize the APFS container down to 2 GiB with diskutil and repack.

Usage: python3 shrink_2g.py IN_3G.dbr OUT_2G.dbr
"""
import hashlib, plistlib, struct, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'drivers/DarwinBoot/Test'))
import packed_ramdisk as pr

TWO_GIB = 2 * 1024**3


def main():
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    blob = src.read_bytes()
    logical, extents = pr.regions(blob)
    print('input logical', logical)
    raw = dst.with_suffix('.raw')
    with raw.open('wb') as f:
        f.truncate(logical)
        for off, data in extents:
            f.seek(off)
            f.write(data)
    att = plistlib.loads(subprocess.check_output([
        'hdiutil', 'attach', '-nomount', '-imagekey', 'diskimage-class=CRawDiskImage', '-plist', str(raw)]))
    devs = [e['dev-entry'] for e in att.get('system-entities', []) if e.get('dev-entry', '').startswith('/dev/disk')]
    print('attached', devs)
    whole = devs[0]
    try:
        r = subprocess.run(['diskutil', 'apfs', 'resizeContainer', whole, '2g'], capture_output=True, text=True)
        print(r.stdout[-3000:])
        print(r.stderr[-1000:])
        print('resize rc', r.returncode)
        if r.returncode != 0:
            return 1
    finally:
        subprocess.run(['hdiutil', 'detach', whole, '-force'], capture_output=True)
    h = raw.open('rb').read(64)
    bs = struct.unpack_from('<I', h, 36)[0]
    blocks = struct.unpack_from('<Q', h, 40)[0]
    print('after shrink: block_size', bs, 'block_count', blocks, '=', blocks * bs, 'B')
    # diskutil's "2g" is decimal 2 GB: it targets ~1,999,998,976 B (488,281 blocks), which is <= 2 GiB
    # (0x80000000) and therefore still takes NativeRamBlock's writable sparse.pages path.
    if blocks * bs > TWO_GIB or blocks * bs < 1500 * 1024 * 1024:
        print('container size out of expected range (want <= 2 GiB and >= 1.5 GB)')
        return 2
    size = blocks * bs
    import os
    os.truncate(raw, size)
    meta = pr.pack(raw, dst)
    raw.unlink()
    print('OUT', dst, dst.stat().st_size, 'B sha256', hashlib.sha256(dst.read_bytes()).hexdigest())
    print('meta', meta)
    return 0


if __name__ == '__main__':
    sys.exit(main())
