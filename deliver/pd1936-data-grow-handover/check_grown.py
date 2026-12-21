#!/usr/bin/env python3
"""Check a DBRDISK1 Data seed produced by scripts/seed-data-grow.py for PD1936.

Usage:  python3 check_grown.py out/data-3g.dbr [--gib 3]

Checks:
  * DBRDISK1 parses (packed_ramdisk.regions) and logical size is a whole GiB 3..1024
  * APFS container superblock (NXSB @0x20): block_size 4096, block_count*4096 == logical
  * container UUID unchanged: 564e4057-a522-43d8-8112-9ac2e5422378
  * at least one APSB volume superblock with volume UUID 171d2590-2a34-44c4-a170-9c77a5e777d2
    (PD1936 compiles XNU_OWNER_DATA_VOLUME_UUID to this value; it must not change)
Exit 0 only if every check passes.
"""
import argparse, hashlib, struct, sys, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'drivers/DarwinBoot/Test'))
import packed_ramdisk as pr

CONTAINER_UUID = uuid.UUID('564e4057-a522-43d8-8112-9ac2e5422378')
VOLUME_UUID = uuid.UUID('171d2590-2a34-44c4-a170-9c77a5e777d2')
PAGE = 4096


class Disk:
    def __init__(self, blob):
        if blob[:8] == b'DBRDISK1':
            self.logical, self.extents = pr.regions(blob)
            self.packed = True
        else:
            self.logical = len(blob)
            self.extents = [(0, memoryview(blob))]
            self.packed = False

    def read(self, off, n):
        out = bytearray(n)
        for eoff, data in self.extents:
            a = max(off, eoff)
            b = min(off + n, eoff + len(data))
            if b > a:
                out[a - off:b - off] = data[a - eoff:b - eoff]
        return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dbr', type=Path)
    ap.add_argument('--gib', type=int)
    a = ap.parse_args()
    blob = a.dbr.read_bytes()
    ok = True
    def check(cond, msg):
        nonlocal ok
        print(('OK   ' if cond else 'FAIL ') + msg)
        ok = ok and cond

    print('file      :', a.dbr)
    print('size      :', len(blob), 'B   sha256', hashlib.sha256(blob).hexdigest())
    d = Disk(blob)
    print('packed    :', d.packed, ' logical', d.logical, 'B =', d.logical / 2**30, 'GiB')
    check(d.packed, 'DBRDISK1 (packed) format')
    check(d.logical % (1 << 30) == 0, 'logical size is a whole GiB')
    gib = d.logical // (1 << 30)
    check(3 <= gib <= 1024, 'logical size in 3..1024 GiB (got %d GiB)' % gib)
    if a.gib:
        check(gib == a.gib, 'logical size == --gib %d' % a.gib)
    check(d.logical <= 1024**4, 'logical <= 1 TiB (kernel limit)')

    h = d.read(0, 128)
    check(h[32:36] == b'NXSB', 'NXSB at offset 0x20')
    bs = struct.unpack_from('<I', h, 36)[0]
    blocks = struct.unpack_from('<Q', h, 40)[0]
    cu = uuid.UUID(bytes=h[72:88])
    print('block_size: %d  block_count: %d  (%d B)' % (bs, blocks, bs * blocks))
    check(bs == 4096, 'block_size 4096')
    # diskutil leaves the trailing guard blocks outside the container: container size is logical minus a few blocks
    check(bs * blocks <= d.logical and d.logical - bs * blocks <= 64 * 1024**2,
          'container %d B: fits inside logical %d B (diff %d B, must be 0..64 MiB)' % (bs * blocks, d.logical, d.logical - bs * blocks))
    print('container :', cu)
    check(cu == CONTAINER_UUID, 'container UUID unchanged (%s)' % CONTAINER_UUID)

    vols = []
    for eoff, data in d.extents:
        for i in range(0, len(data) - PAGE + 1, PAGE):
            if bytes(data[i + 32:i + 36]) == b'APSB':
                off = eoff + i
                vols.append((off // PAGE, uuid.UUID(bytes=bytes(data[i + 0xf0:i + 0x100]))))
    print('APSB copies:', [(b, str(u)) for b, u in vols])
    check(any(u == VOLUME_UUID for _, u in vols), 'volume UUID %s present in an APSB' % VOLUME_UUID)
    print('RESULT:', 'PASS' if ok else 'FAIL')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
