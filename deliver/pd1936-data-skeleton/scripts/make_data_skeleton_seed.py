#!/usr/bin/env python3
"""cx80: build a clean 2 GB APFS Data seed on macOS and populate the nabu Data skeleton.

Route (the nabu/zzweiqing "empty Data + directory skeleton" idea, without nabu's XNU patch):
  1. hdiutil attach -nomount a fresh 2 GiB sparse raw file (whole-disk APFS container, no GPT)
  2. diskutil apfs create <device> PD1936ROOT   (real macOS APFS formatter)
  3. write the nabu DIRECTORIES / SYMLINKS / LAUNCHD_FILES / SETUP_FILES / FRAMEBUFFER_FILES
     table (vendored verbatim in nabu_data_skeleton.py) with exact modes and owners
  4. detach, diskutil apfs resizeContainer ... 2g  -> 1,999,998,976 B / 488,281 blocks
  5. patch the random container/volume UUIDs back to the fixed PD1936 values (every NXSB/APSB
     copy, each rewritten block's Fletcher64 checksum recomputed), re-attach, fsck_apfs -n
  6. packed_ramdisk.pack -> DBRDISK1

Run on the macOS GitHub Actions runner (as root: the script calls chown):  sudo python3 ...
"""
import argparse
import hashlib
import json
import mmap
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent                          # deliver/pd1936-data-skeleton
DELIVER = HERE.parents[1]                     # deliver
sys.path.insert(0, str(HERE))
import nabu_data_skeleton as nabu             # vendored reference tables, constants only
sys.path.insert(0, str(DELIVER / 'pd1936-data-grow-handover/drivers/DarwinBoot/Test'))
import packed_ramdisk as pr

CONTAINER_UUID = uuid.UUID('564e4057-a522-43d8-8112-9ac2e5422378')
VOLUME_UUID = uuid.UUID('171d2590-2a34-44c4-a170-9c77a5e777d2')
VOLUME_NAME = 'PD1936ROOT'
TWO_GIB = 2 * 1024 ** 3
EXPECTED_BLOCKS = 488281
EXPECTED_BYTES = 1999998976
BS = 4096
PAGE = 4096

os.environ['PATH'] = '/usr/sbin:/sbin:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:' + os.environ.get('PATH', '')


def log(*args):
    print('[cx80]', *args, flush=True)


def run(args, check=True, timeout=900):
    cmd = [str(a) for a in args]
    log('$', ' '.join(cmd))
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    out = (p.stdout or '') + (p.stderr or '')
    if out:
        print(out[-6000:], flush=True)
    if check and p.returncode != 0:
        raise RuntimeError('command failed rc=%d: %s' % (p.returncode, ' '.join(cmd)))
    return p


# ---------------------------------------------------------------- APFS discovery

def apfs_containers():
    p = subprocess.run(['diskutil', 'apfs', 'list', '-plist'], capture_output=True, text=True, timeout=180)
    if p.returncode != 0:
        return []
    try:
        d = plistlib.loads(p.stdout.encode())
    except Exception:
        return []
    return d.get('Containers', []) or []


def store_ids(c):
    return [str(ps.get('DeviceIdentifier')) for ps in (c.get('PhysicalStores') or [])
            if isinstance(ps, dict) and ps.get('DeviceIdentifier')]


def wait_for_container(store, timeout=90, volname=None):
    base = store.rsplit('/', 1)[-1]
    deadline = time.time() + timeout
    while time.time() < deadline:
        cs = apfs_containers()
        for c in cs:
            if base in store_ids(c):
                return c
        if volname:
            for c in cs:
                for v in (c.get('Volumes') or []):
                    if v.get('VolumeName') == volname:
                        return c
        time.sleep(1)
    return None


def dev_from_volume(vol):
    for k in ('DeviceIdentifier', 'APFSVolumeDeviceIdentifier', 'DeviceID'):
        v = vol.get(k)
        if v and re.search(r'disk\d+s\d+', str(v)):
            return str(v)

    def rec(o):
        if isinstance(o, str) and re.search(r'disk\d+s\d+$', o):
            return o
        if isinstance(o, dict):
            for vv in o.values():
                r = rec(vv)
                if r:
                    return r
        if isinstance(o, list):
            for vv in o:
                r = rec(vv)
                if r:
                    return r
        return None
    return rec(vol)


def pick_volume(c, name):
    vols = c.get('Volumes') or []
    for v in vols:
        if v.get('VolumeName') == name:
            return v
    return vols[0] if vols else None


def diskutil_info_plist(dev):
    p = subprocess.run(['diskutil', 'info', '-plist', dev], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        return {}
    try:
        return plistlib.loads(p.stdout.encode())
    except Exception:
        return {}


def ensure_mounted(vdev):
    info = diskutil_info_plist(vdev)
    mp = info.get('MountPoint')
    if not mp:
        run(['diskutil', 'mount', vdev], check=False)
        for _ in range(20):
            info = diskutil_info_plist(vdev)
            mp = info.get('MountPoint')
            if mp:
                break
            time.sleep(0.5)
    if not mp:
        raise RuntimeError('volume %s has no mount point' % vdev)
    return mp, info


def attach_raw(raw):
    p = run(['hdiutil', 'attach', '-nomount', '-nobrowse',
             '-imagekey', 'diskimage-class=CRawDiskImage', '-plist', str(raw)])
    att = plistlib.loads(p.stdout.encode())
    devs = [e.get('dev-entry') for e in att.get('system-entities', []) or []
            if re.fullmatch(r'/dev/disk\d+', e.get('dev-entry', '') or '')]
    log('attach candidates:', devs)
    if not devs:
        raise RuntimeError('hdiutil attach returned no /dev/disk device')
    return devs[0], att


def detach(store):
    p = run(['hdiutil', 'detach', store, '-force'], check=False)
    if p.returncode != 0:
        log('WARNING detach rc', p.returncode)


# ---------------------------------------------------------------- skeleton tables

def expected_tables():
    dirs = {rel: (int(mode), int(uid), int(gid)) for rel, mode, uid, gid in nabu.DIRECTORIES}
    syms = {rel: target for rel, target in nabu.SYMLINKS}
    files = {}
    for rel, content in nabu.LAUNCHD_FILES:
        files[rel] = (bytes(content), 0o644, 0, 0)
    for rel, content in nabu.SETUP_FILES:
        files[rel] = (bytes(content), 0o600, 501, 501)
    for rel, content, uid in nabu.FRAMEBUFFER_FILES:
        files[rel] = (bytes(content), 0o644, int(uid), int(uid))
    return dirs, syms, files


def write_skeleton(mount):
    dirs, syms, files = expected_tables()
    assert len(dirs) == len(nabu.DIRECTORIES), 'duplicate dir in nabu table'
    assert len(files) == (len(nabu.LAUNCHD_FILES) + len(nabu.SETUP_FILES) + len(nabu.FRAMEBUFFER_FILES))
    for rel, (mode, uid, gid) in dirs.items():
        p = os.path.join(mount, rel)
        if os.path.lexists(p):
            raise RuntimeError('unexpected pre-existing dir ' + rel)
        parent = os.path.dirname(p)
        if not os.path.isdir(parent):
            raise RuntimeError('parent dir missing for ' + rel)
        os.mkdir(p)
        os.chmod(p, mode)
        os.chown(p, uid, gid)
    for rel, (content, mode, uid, gid) in files.items():
        p = os.path.join(mount, rel)
        if os.path.lexists(p):
            raise RuntimeError('unexpected pre-existing file ' + rel)
        parent = os.path.dirname(p)
        if not os.path.isdir(parent):
            raise RuntimeError('parent dir missing for ' + rel)
        with open(p, 'wb') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(p, mode)
        os.chown(p, uid, gid)
    for rel, target in syms.items():
        p = os.path.join(mount, rel)
        if os.path.lexists(p):
            raise RuntimeError('unexpected pre-existing symlink ' + rel)
        os.symlink(target, p)
        os.lchown(p, 0, 0)
    # root directory itself: the reference volume root is root:wheel 0755
    os.chmod(mount, 0o755)
    os.chown(mount, 0, 0)


TYPE = {stat.S_IFDIR: 'dir', stat.S_IFLNK: 'lnk', stat.S_IFREG: 'file'}


def inventory(mount):
    rows = []

    def add(rel, p, st):
        kind = TYPE.get(stat.S_IFMT(st.st_mode), 'other')
        row = {'path': rel, 'type': kind, 'mode': '%04o' % stat.S_IMODE(st.st_mode),
               'mode_int': stat.S_IMODE(st.st_mode), 'uid': st.st_uid, 'gid': st.st_gid}
        if kind == 'lnk':
            row['target'] = os.readlink(p)
        if kind == 'file':
            data = open(p, 'rb').read()
            row['size'] = len(data)
            row['sha256'] = hashlib.sha256(data).hexdigest()
        rows.append(row)

    add('', mount, os.lstat(mount))
    for dirpath, dirnames, filenames in os.walk(mount, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, mount).replace(os.sep, '/')
            add(rel, p, os.lstat(p))
    rows.sort(key=lambda r: r['path'])
    return rows


def validate(rows, strict=True):
    dirs, syms, files = expected_tables()
    got = {r['path']: r for r in rows if r['path']}
    problems = []
    for rel, (mode, uid, gid) in dirs.items():
        r = got.get(rel)
        if not r or r['type'] != 'dir':
            problems.append('missing dir ' + rel)
            continue
        if (r['mode_int'], r['uid'], r['gid']) != (mode, uid, gid):
            problems.append('dir attrs %s: got %s %d:%d want %o %d:%d' % (
                rel, r['mode'], r['uid'], r['gid'], mode, uid, gid))
    for rel, target in syms.items():
        r = got.get(rel)
        if not r or r['type'] != 'lnk' or r.get('target') != target:
            problems.append('symlink mismatch ' + rel + ' -> ' + str(r and r.get('target')))
    for rel, (content, mode, uid, gid) in files.items():
        r = got.get(rel)
        if not r or r['type'] != 'file':
            problems.append('missing file ' + rel)
            continue
        want_sha = hashlib.sha256(content).hexdigest()
        if r.get('sha256') != want_sha or r.get('size') != len(content):
            problems.append('file content mismatch ' + rel)
        if (r['mode_int'], r['uid'], r['gid']) != (mode, uid, gid):
            problems.append('file attrs %s: got %s %d:%d want %o %d:%d' % (
                rel, r['mode'], r['uid'], r['gid'], mode, uid, gid))
    extra = sorted(set(got) - set(dirs) - set(syms) - set(files))
    if strict and extra:
        problems.append('extra entries: %r' % (extra,))
    return problems, extra


def cleanup_extra(mount, extra):
    removed = []
    # children first: removing a directory extra already removes its listed children
    for rel in sorted(extra, key=lambda r: r.count('/'), reverse=True):
        p = os.path.join(mount, rel)
        if not os.path.lexists(p):
            continue
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
        else:
            os.unlink(p)
        removed.append(rel)
    return removed


def fmt_inventory(rows):
    lines = []
    for r in rows:
        if r['type'] == 'lnk':
            lines.append('%-4s %s %5d:%-5d %s -> %s' % (r['type'], r['mode'], r['uid'], r['gid'], r['path'] or '/', r['target']))
        elif r['type'] == 'file':
            lines.append('%-4s %s %5d:%-5d %s  %d %s' % (r['type'], r['mode'], r['uid'], r['gid'], r['path'] or '/', r['size'], r['sha256']))
        else:
            lines.append('%-4s %s %5d:%-5d %s' % (r['type'], r['mode'], r['uid'], r['gid'], r['path'] or '/'))
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- UUID patch

def fletcher_ck(block):
    s1 = s2 = 0
    for i in range(8, len(block), 4):
        w = struct.unpack_from('<I', block, i)[0]
        s1 = (s1 + w) % 0xFFFFFFFF
        s2 = (s2 + s1) % 0xFFFFFFFF
    ck = 0xFFFFFFFF - ((s1 + s2) % 0xFFFFFFFF)
    second = 0xFFFFFFFF - ((s1 + ck) % 0xFFFFFFFF)
    return (second << 32) | ck


def scan_meta(raw_path, bs, count):
    """read the fixed superblock UUID fields from the formatted (pre-patch) container"""
    with open(raw_path, 'rb') as f:
        h = f.read(BS)
        if h[32:36] != b'NXSB':
            raise RuntimeError('block 0 is not NXSB')
        cont = h[0x48:0x58]
        vols = []
        for bno in range(count):
            f.seek(bno * bs + 32)
            if f.read(4) == b'APSB':
                f.seek(bno * bs + 0xf0)
                vols.append((bno, f.read(16)))
        return cont, vols


def patch_uuids(raw_path, bs, count):
    log('--- patch UUIDs to fixed PD1936 values')
    old_c, vols = scan_meta(raw_path, bs, count)
    if not vols:
        raise RuntimeError('no APSB block found')
    old_v = vols[0][1]
    for bno, v in vols:
        if v != old_v:
            raise RuntimeError('APSB copies disagree: block %d' % bno)
    log('formatted container UUID', str(uuid.UUID(bytes=old_c)))
    log('formatted volume UUID   ', str(uuid.UUID(bytes=old_v)), 'in APSB blocks', [b for b, _ in vols])
    new_c, new_v = CONTAINER_UUID.bytes, VOLUME_UUID.bytes
    if old_c == new_c and old_v == new_v:
        log('UUIDs already fixed; nothing to patch')
    with open(raw_path, 'r+b') as f:
        mm = mmap.mmap(f.fileno(), 0)
        try:
            hits = []
            for label, pat in (('container', old_c), ('volume', old_v)):
                pos = 0
                while True:
                    pos = mm.find(pat, pos)
                    if pos < 0:
                        break
                    hits.append((pos, label))
                    pos += 1
            log('pre-patch UUID hits:', len(hits), 'container=', sum(1 for _, l in hits if l == 'container'),
                'volume=', sum(1 for _, l in hits if l == 'volume'))
            blocks = sorted({pos // bs for pos, _ in hits})
            patched = []
            for bno in blocks:
                blk = bytes(mm[bno * bs:(bno + 1) * bs])
                stored = struct.unpack_from('<Q', blk, 0)[0]
                if fletcher_ck(blk) != stored:
                    raise RuntimeError('UUID hit in a block with an invalid checksum: block %d' % bno)
                nb = bytearray(blk.replace(old_c, new_c).replace(old_v, new_v))
                struct.pack_into('<Q', nb, 0, fletcher_ck(nb))
                mm[bno * bs:(bno + 1) * bs] = nb
                patched.append({'block': bno, 'oid': struct.unpack_from('<Q', blk, 8)[0],
                                'type': hex(struct.unpack_from('<I', blk, 24)[0]),
                                'magic': blk[32:36].decode('latin1')})
            mm.flush()
            leftover = mm.find(old_c) >= 0 or mm.find(old_v) >= 0
            if leftover:
                raise RuntimeError('old UUID still present after patch')
            log('patched %d blocks:' % len(patched), patched)
            log('post-patch hits container=', mm.find(new_c) >= 0, '; block0 uuid=', uuid.UUID(bytes=bytes(mm[0x48:0x58])))
        finally:
            mm.close()
    return {'formatted_container_uuid': str(uuid.UUID(bytes=old_c)),
            'formatted_volume_uuid': str(uuid.UUID(bytes=old_v)),
            'volume_uuid_apsb_blocks': [b for b, _ in vols],
            'patched_blocks': patched}


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--outdir', type=Path, required=True)
    ap.add_argument('--keep-raw', action='store_true')
    args = ap.parse_args()
    outdir = args.outdir.resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    work = outdir / 'work'
    work.mkdir(parents=True, exist_ok=True)
    raw = work / 'seed.raw'
    dbr = outdir / 'seed-data.cx80-2g.dbr'
    report_path = outdir / 'report.json'
    inv_path = outdir / 'tree-inventory.txt'
    if dbr.exists():
        raise SystemExit('refuse to overwrite ' + str(dbr))

    report = {'round': 'cx80', 'route': 'clean APFS volume populated with the nabu Data skeleton, UUID-patched, repacked'}
    dirs, syms, files = expected_tables()
    report['expected'] = {'dirs': len(dirs), 'symlinks': len(syms), 'files': len(files),
                          'file_names': sorted(files), 'symlink_targets': syms}

    log('=== 1. create 2 GiB raw + attach as whole-disk raw image')
    with open(raw, 'wb') as f:
        f.truncate(TWO_GIB)
    store, att = attach_raw(raw)
    log('attached', store)

    ok = False
    try:
        log('=== 2. diskutil apfs create whole-disk container + volume', VOLUME_NAME)
        p = run(['diskutil', 'apfs', 'create', store, VOLUME_NAME], check=False)
        if p.returncode != 0:
            log('create failed; fallback createContainer + addVolume')
            run(['diskutil', 'apfs', 'createContainer', store])
            c = wait_for_container(store, 90)
            if not c:
                raise RuntimeError('no container after createContainer')
            ref = c.get('ContainerReference') or c.get('APFSContainerReference')
            run(['diskutil', 'apfs', 'addVolume', ref, 'APFS', VOLUME_NAME])
        else:
            c = wait_for_container(store, 90, volname=VOLUME_NAME)
            if not c:
                raise RuntimeError('no container after apfs create')
        log('container:', json.dumps({k: v for k, v in c.items() if k in ('ContainerReference', 'APFSContainerUUID', 'Volumes')}, default=str)[:2000])
        vol = pick_volume(c, VOLUME_NAME)
        if not vol:
            raise RuntimeError('created container has no volume')
        vdev = dev_from_volume(vol)
        log('volume device', vdev)
        report['hdiutil_attach_container_plist_keys'] = sorted(c.keys())
        report['volume_device'] = vdev
        mp, info = ensure_mounted(vdev)
        log('mountpoint', mp)
        report['mountpoint'] = mp
        report['diskutil_info_mount_keys'] = {k: info.get(k) for k in ('VolumeName', 'FilesystemType', 'MountPoint',
                                                                      'VolumeUUID', 'APFSVolumeUUID', 'DiskUUID',
                                                                      'APFSContainerReference') if k in info}
        # ownership must be persisted for the numeric uid/gid we write
        run(['diskutil', 'enableOwnership', vdev], check=False)
        before = sorted(os.listdir(mp))
        log('root entries before write:', before)

        log('=== 3. write nabu skeleton (%d dirs, %d symlinks, %d files)' % (len(dirs), len(syms), len(files)))
        write_skeleton(mp)
        os.sync()
        time.sleep(0.5)
        rows = inventory(mp)
        inv_path.write_text(fmt_inventory(rows), encoding='utf-8')
        problems, extra = validate(rows, strict=False)
        log('inventory rows:', len(rows), 'extra:', extra)
        removed_all = []
        for attempt in range(5):
            if not extra:
                break
            removed = cleanup_extra(mp, extra)
            log('removed extra macOS metadata entries (try %d):' % (attempt + 1), removed)
            removed_all += removed
            os.sync()
            time.sleep(1)
            rows = inventory(mp)
            problems, extra = validate(rows, strict=False)
        inv_path.write_text(fmt_inventory(rows), encoding='utf-8')
        if removed_all:
            report['removed_extra_entries'] = removed_all
        if extra:
            log('WARNING: macOS metadata entries reappeared after cleanup; left in place:', extra)
            report['extra_remaining'] = extra
        if problems:
            for pr_ in problems[:40]:
                log('PROBLEM', pr_)
            raise RuntimeError('skeleton validation failed (%d problems)' % len(problems))
        extra_set = set(extra)
        counts = {t: sum(1 for r in rows if r['type'] == t and r['path'] and r['path'] not in extra_set)
                  for t in ('dir', 'file', 'lnk')}
        log('validated skeleton:', counts, 'extra_left:', extra, 'root mode', rows[0]['mode'], rows[0]['uid'], rows[0]['gid'])
        report['counts'] = counts
        report['root'] = {k: rows[0][k] for k in ('mode', 'uid', 'gid')}
        report['file_sha256'] = {r['path']: r['sha256'] for r in rows if r['type'] == 'file'}
        report['validation'] = ('OK: all modes/uids/gids/targets/file sha256 match the nabu tables'
                                + ('; macos hidden extras left: %r' % (extra,) if extra else '; no extras'))
        os.sync()
        time.sleep(1)
        ok = True
    finally:
        detach(store)
    if not ok:
        raise RuntimeError('skeleton stage failed')

    log('=== 4. shrink container to diskutil 2g (decimal ~2 GB)')
    store, att = attach_raw(raw)
    try:
        c = wait_for_container(store, 90)
        if not c:
            raise RuntimeError('container missing after re-attach')
        ref = c.get('ContainerReference') or c.get('APFSContainerReference')
        p = run(['diskutil', 'apfs', 'resizeContainer', ref, '2g'], check=False)
        if p.returncode != 0:
            raise RuntimeError('resizeContainer failed rc=%d' % p.returncode)
    finally:
        detach(store)
    with open(raw, 'rb') as f:
        h = f.read(64)
    bs = struct.unpack_from('<I', h, 36)[0]
    count = struct.unpack_from('<Q', h, 40)[0]
    size = bs * count
    log('after shrink: block_size', bs, 'block_count', count, '=', size, 'B')
    if bs != BS:
        raise RuntimeError('block size is not 4096: %d' % bs)
    if size > TWO_GIB or size < 1500 * 1024 ** 2:
        raise RuntimeError('container size out of range: %d' % size)
    if size != EXPECTED_BYTES:
        log('WARNING container size %d != expected %d' % (size, EXPECTED_BYTES))
    os.truncate(raw, size)
    report['block_size'] = bs
    report['block_count'] = count
    report['logical_bytes'] = size

    log('=== 5. patch UUIDs; re-attach, fsck_apfs -n, verify Disk UUIDs')
    report['uuid_patch'] = patch_uuids(raw, bs, count)

    store, att = attach_raw(raw)
    try:
        c = wait_for_container(store, 90)
        if not c:
            raise RuntimeError('container missing after UUID patch attach')
        cu = str(c.get('APFSContainerUUID', '')).upper()
        log('diskutil APFSContainerUUID', cu)
        if cu != str(CONTAINER_UUID).upper():
            raise RuntimeError('container UUID mismatch: %s' % cu)
        vol = pick_volume(c, VOLUME_NAME)
        vdev = dev_from_volume(vol) if vol else None
        log('volume after patch:', (vol or {}).get('VolumeName'), vdev)
        if not vdev:
            # fall back to whatever volume the patched container exports
            vols = c.get('Volumes') or []
            if vols:
                vdev = dev_from_volume(vols[0])
        if not vdev:
            raise RuntimeError('no volume device after patch')
        vpath = vdev if vdev.startswith('/dev/') else '/dev/' + vdev
        vu = str((vol or {}).get('APFSVolumeUUID', '')).upper()
        log('diskutil APFSVolumeUUID (apfs list)', vu)
        info = diskutil_info_plist(vpath)
        blob = json.dumps(info, default=str).upper()
        log('diskutil info -plist uuid fields:', {k: info.get(k) for k in info if 'uuid' in k.lower()})
        if vu != str(VOLUME_UUID).upper() and str(VOLUME_UUID).upper() not in blob:
            raise RuntimeError('volume UUID mismatch: apfs list=%s' % vu)
        report['diskutil_apfs_list_volume_uuid'] = vu
        report['diskutil_info_uuid_fields'] = {k: info.get(k) for k in info if 'uuid' in k.lower()}
        fsck = run(['fsck_apfs', '-n', vpath], check=False, timeout=1200)
        report['fsck_apfs_n_rc'] = fsck.returncode
        report['fsck_apfs_n_tail'] = ((fsck.stdout or '') + (fsck.stderr or ''))[-2000:]
        if fsck.returncode != 0:
            raise RuntimeError('fsck_apfs -n failed rc=%d' % fsck.returncode)
    finally:
        detach(store)

    log('=== 6. pack DBRDISK1')
    meta = pr.pack(raw, dbr)
    log('packed meta', json.dumps(meta, indent=2))
    if meta.get('bytes') != size:
        raise RuntimeError('packed logical %r != %d' % (meta.get('bytes'), size))
    with raw.open('rb') as f:
        base = f.read(bs)
        apsb = report['uuid_patch']['volume_uuid_apsb_blocks'][0]
        f.seek(apsb * bs + 0xf0)
        vbytes = f.read(16)
    report['packed'] = {k: meta[k] for k in meta}
    report['seed_file'] = str(dbr)
    report['seed_file_bytes'] = dbr.stat().st_size
    report['seed_file_sha256'] = hashlib.sha256(dbr.read_bytes()).hexdigest()
    report['logical_sha256'] = meta.get('sha256')
    report['first_page_nxsb'] = base[32:36].decode('latin1')
    report['container_uuid_at_0x48'] = str(uuid.UUID(bytes=base[0x48:0x58]))
    report['volume_uuid_at_0xf0'] = str(uuid.UUID(bytes=vbytes))
    report['expected_container_uuid'] = str(CONTAINER_UUID)
    report['expected_volume_uuid'] = str(VOLUME_UUID)
    assert report['container_uuid_at_0x48'].lower() == str(CONTAINER_UUID)
    assert report['volume_uuid_at_0xf0'].lower() == str(VOLUME_UUID)
    report['ok'] = True
    report_path.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    log('=== DONE:', json.dumps({'seed_file_bytes': report['seed_file_bytes'],
                                 'seed_file_sha256': report['seed_file_sha256'],
                                 'logical_bytes': size, 'logical_sha256': report['logical_sha256'],
                                 'block_count': count, 'directory_count': len(dirs),
                                 'symlink_count': len(syms), 'file_count': len(files)}))
    if not args.keep_raw:
        raw.unlink()
        try:
            work.rmdir()
        except OSError:
            pass


if __name__ == '__main__':
    main()
