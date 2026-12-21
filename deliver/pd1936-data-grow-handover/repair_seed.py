#!/usr/bin/env python3
"""Repair a PD1936 Data seed (DBRDISK1 packed or raw) with macOS fsck_apfs -y.

Usage: python3 repair_seed.py IN.dbr OUT.dbr

1. unpack DBRDISK1 -> sparse raw file (logical size)
2. hdiutil attach -nomount (CRawDiskImage)
3. /sbin/fsck_apfs -y -n?  (we pass -y: repair)
4. detach, packed_ramdisk.pack(raw, OUT.dbr)
Prints the fsck output tail and the resulting file size/sha256.
"""
import hashlib, plistlib, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'drivers/DarwinBoot/Test'))
import packed_ramdisk as pr


def main():
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    blob = src.read_bytes()
    if blob[:8] == b'DBRDISK1':
        logical, extents = pr.regions(blob)
    else:
        logical = len(blob)
        extents = None
    raw = dst.with_suffix('.raw')
    if extents is None:
        raw.write_bytes(blob)
    else:
        with raw.open('wb') as f:
            f.truncate(logical)
            for off, data in extents:
                f.seek(off)
                f.write(data)
    print('raw', raw, raw.stat().st_size, 'B')
    out = subprocess.check_output(['hdiutil', 'attach', '-nomount', '-imagekey', 'diskimage-class=CRawDiskImage',
                                   '-plist', str(raw)])
    att = plistlib.loads(out)
    devs = [e['dev-entry'] for e in att.get('system-entities', []) if e.get('dev-entry', '').startswith('/dev/disk')]
    print('attached:', devs)
    if not devs:
        print('no device'); return 1
    whole = devs[0]
    rdev = '/dev/r' + whole[len('/dev/'):]
    try:
        # fsck on the whole disk checks the container and every volume
        r = subprocess.run(['fsck_apfs', '-y', rdev], capture_output=True, text=True)
        print('=== fsck_apfs -y rc', r.returncode)
        print('\n'.join((r.stdout + r.stderr).splitlines()[-60:]))
    finally:
        subprocess.run(['hdiutil', 'detach', whole, '-force'], capture_output=True)
    meta = pr.pack(raw, dst)
    raw.unlink()
    print('repaired:', dst, dst.stat().st_size, 'B sha256', hashlib.sha256(dst.read_bytes()).hexdigest(), meta)
    return 0 if r.returncode in (0, 1) else 2


if __name__ == '__main__':
    sys.exit(main())
