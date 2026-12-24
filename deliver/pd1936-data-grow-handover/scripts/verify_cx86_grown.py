#!/usr/bin/env python3
"""Verify a PD1936 Data seed grown on macOS with scripts/seed-data-grow.py (cx86).

Reads the packed DBRDISK1 output with drivers/DarwinBoot/Test/packed_ramdisk.regions:
  * file size and sha256;
  * logical bytes == GIB * 2**30; NXSB block_size 4096; block_count == GIB * 2**30 / 4096;
  * NXSB Fletcher64 checksum; container UUID 564e4057-a522-43d8-8112-9ac2e5422378;
  * every APSB page found in the packed extents carries volume UUID 171d2590-2a34-44c4-a170-9c77a5e777d2;
  * official packed_ramdisk.logical_hash(): for > 2 GiB this is the SHNGSEED2 seed identity
    the native block driver computes (size + nonzero pages with their indexes).
Then it unpacks the packed extents into a sparse raw file, attaches it with hdiutil -nomount
(-plist gives the physical store, e.g. /dev/disk2, and the synthesized APFS container disk,
e.g. /dev/disk3; diskutil apfs list is queried with the container reference and matched on
PhysicalStores == the attached physical store), checks the container/volume UUIDs, runs
`fsck_apfs -n` on the volume device, and detaches again. Writes a JSON report; exit 0 only
if every check passes. The input seed is never modified. Run with sudo on macOS.
"""
import argparse
import hashlib
import json
import plistlib
import re
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / 'drivers/DarwinBoot/Test'))
import packed_ramdisk as pr

PAGE = 4096
GIB = 1024 ** 3
CONTAINER_UUID = uuid.UUID('564e4057-a522-43d8-8112-9ac2e5422378')
VOLUME_UUID = uuid.UUID('171d2590-2a34-44c4-a170-9c77a5e777d2')
ZERO_PAGE = bytes(PAGE)
CONTAINER_HINT = 'EF57347C-0000-11AA-AA11-00306543ECAC'


def fletcher64(data):
    s1 = s2 = 0
    for i in range(0, len(data), 4):
        s1 = (s1 + struct.unpack_from('<I', data, i)[0]) % 0xffffffff
        s2 = (s2 + s1) % 0xffffffff
    return (s2 << 32) | (0xffffffff - ((s1 + s2) % 0xffffffff))


def run(cmd, timeout=1800):
    t0 = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return dict(cmd=cmd, rc=p.returncode, stdout=p.stdout, stderr=p.stderr,
                seconds=round(time.monotonic() - t0, 2))


def log(*args):
    print(*args, flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('seed', type=Path)
    ap.add_argument('--gib', type=int, required=True)
    ap.add_argument('--report', type=Path)
    ap.add_argument('--skip-fsck', action='store_true', help='only inspect the packed file (local smoke tests)')
    args = ap.parse_args()

    started = time.monotonic()
    gib = args.gib
    target = gib * GIB
    expected_blocks = target // PAGE
    checks = {}
    notes = []
    report = {
        'tool': 'verify_cx86_grown.py',
        'seed': str(args.seed),
        'gib': gib,
        'expected_logical_bytes': target,
        'expected_block_count': expected_blocks,
        'expected_container_uuid': str(CONTAINER_UUID),
        'expected_volume_uuid': str(VOLUME_UUID),
    }

    def record(name, ok, detail=None):
        checks[name] = bool(ok)
        if detail is not None:
            report['checks_detail'] = report.get('checks_detail', {})
            report['checks_detail'][name] = detail
        log(('OK   ' if ok else 'FAIL ') + name + ((' :: ' + str(detail)) if detail is not None else ''))
        return bool(ok)

    blob = args.seed.read_bytes()
    report['seed_file_bytes'] = len(blob)
    report['seed_file_sha256'] = hashlib.sha256(blob).hexdigest()
    log('seed file :', args.seed, len(blob), 'B  sha256', report['seed_file_sha256'])

    packed_ok = True
    try:
        logical, extents = pr.regions(blob)
    except Exception as exc:  # noqa: BLE001 - report the parse error
        packed_ok = False
        logical, extents = len(blob), []
        notes.append('packed_ramdisk.regions failed: %r' % (exc,))
    record('packed_dbrdisk1', packed_ok)
    report['logical_bytes'] = logical
    report['extent_count'] = len(extents)
    report['extents'] = [{'offset': int(off), 'length': len(data)} for off, data in extents]

    nonzero_pages = 0
    for _, data in extents:
        for i in range(0, len(data), PAGE):
            if bytes(data[i:i + PAGE]) != ZERO_PAGE:
                nonzero_pages += 1
    report['nonzero_pages'] = nonzero_pages

    try:
        report['logical_sha256'] = pr.logical_hash(logical, extents)
    except Exception as exc:  # noqa: BLE001
        report['logical_sha256'] = None
        notes.append('logical_hash failed: %r' % (exc,))
    report['logical_sha256_definition'] = (
        'sha256 over logical zero-padded extents' if logical <= pr.PLAIN_HASH_LIMIT
        else 'SHNGSEED2 seed identity via packed_ramdisk.logical_hash (size + nonzero pages with indexes)')
    log('logical   :', logical, 'B  sha256', report['logical_sha256'], '(' + report['logical_sha256_definition'] + ')')

    record('logical_bytes_eq_gib', logical == target, '%d == %d' % (logical, target))
    record('logical_is_whole_gib', logical % GIB == 0)

    header = bytearray(PAGE)
    for off, data in extents:
        a = max(0, off)
        b = min(PAGE, off + len(data))
        if b > a:
            header[a:b] = bytes(data[a - off:b - off])
    header = bytes(header)

    bs = blocks = None
    cu = None
    stored_ck = calc_ck = None
    nx_magic = header[32:36]
    record('nx_magic_NXSB', nx_magic == b'NXSB', nx_magic.decode('ascii', 'replace'))
    if nx_magic == b'NXSB':
        bs = struct.unpack_from('<I', header, 36)[0]
        blocks = struct.unpack_from('<Q', header, 40)[0]
        cu = uuid.UUID(bytes=header[72:88])
        stored_ck = struct.unpack_from('<Q', header, 0)[0]
        calc_ck = fletcher64(header[8:])
    report['nx_block_size'] = bs
    report['nx_block_count'] = blocks
    report['nx_container_uuid'] = str(cu) if cu else None
    report['nx_checksum_stored'] = ('0x%016x' % stored_ck) if stored_ck is not None else None
    report['nx_checksum_calculated'] = ('0x%016x' % calc_ck) if calc_ck is not None else None
    report['nx_container_bytes'] = (bs * blocks) if (bs and blocks) else None
    log('NXSB      : block_size', bs, 'block_count', blocks, 'container bytes', report['nx_container_bytes'],
        'container uuid', cu)
    record('nx_block_size_4096', bs == 4096, bs)
    record('block_count_eq_gib_blocks', blocks == expected_blocks, '%r == %d' % (blocks, expected_blocks))
    if bs and blocks:
        record('container_fits_logical', bs * blocks <= logical and logical - bs * blocks <= 64 * 1024 ** 2,
               'logical - container = %d B' % (logical - bs * blocks))
    record('nx_checksum_ok', stored_ck is not None and stored_ck == calc_ck)
    record('container_uuid_kept', cu == CONTAINER_UUID, str(cu))

    apsb = []
    for off, data in extents:
        base_page = off // PAGE
        for i in range(0, len(data) - PAGE + 1, PAGE):
            if bytes(data[i + 32:i + 36]) == b'APSB':
                apsb.append({
                    'block': base_page + i // PAGE,
                    'offset': int(off + i),
                    'volume_uuid': str(uuid.UUID(bytes=bytes(data[i + 0xf0:i + 0x100]))),
                })
    report['apsb_copies'] = apsb
    log('APSB      :', [(a['block'], a['volume_uuid']) for a in apsb])
    record('apsb_present', bool(apsb))
    record('volume_uuid_kept_in_every_apsb', bool(apsb) and all(a['volume_uuid'] == str(VOLUME_UUID) for a in apsb))

    if args.skip_fsck:
        report['disk_verification'] = 'skipped (--skip-fsck)'
        notes.append('fsck skipped with --skip-fsck')
    elif not packed_ok or not extents:
        report['disk_verification'] = 'not attempted: packed parse failed'
        record('disk_verification_performed', False, 'packed parse failed')
    else:
        tmp_parent = (args.report.parent if args.report else args.seed.parent).resolve()
        with tempfile.TemporaryDirectory(prefix='verify-cx86-', dir=str(tmp_parent)) as scratch:
            raw = Path(scratch) / 'grown.raw'
            t0 = time.monotonic()
            with raw.open('wb') as fh:
                fh.truncate(logical)
                for off, data in extents:
                    fh.seek(off)
                    fh.write(data)
            st = raw.stat()
            report['unpack_raw_bytes'] = st.st_size
            report['unpack_allocated_bytes'] = getattr(st, 'st_blocks', 0) * 512
            report['unpack_seconds'] = round(time.monotonic() - t0, 2)
            log('unpacked sparse raw:', st.st_size, 'B logical,', report['unpack_allocated_bytes'],
                'B allocated, in %.2fs' % report['unpack_seconds'])
            report['disk_verification'] = 'attempted'
            store = None
            reference = None
            try:
                att = run(['hdiutil', 'attach', '-imagekey', 'diskimage-class=CRawDiskImage',
                           '-nomount', '-nobrowse', '-plist', str(raw)], timeout=1800)
                report['hdiutil_attach_rc'] = att['rc']
                report['hdiutil_attach_seconds'] = att['seconds']
                log('hdiutil attach rc', att['rc'], 'in', att['seconds'], 's')
                if att['rc'] != 0:
                    notes.append('hdiutil attach failed: ' + (att['stdout'] + att['stderr'])[-1000:])
                record('hdiutil_attach_ok', att['rc'] == 0, att['rc'])
                if att['rc'] == 0:
                    attached = plistlib.loads(att['stdout'].encode())
                    physical, containers = set(), set()
                    for entry in attached.get('system-entities', []) or []:
                        dev = entry.get('dev-entry', '') or ''
                        if not re.fullmatch(r'/dev/disk\d+', dev):
                            continue
                        if (entry.get('content-hint', '') or '').upper() == CONTAINER_HINT:
                            containers.add(dev)
                        else:
                            physical.add(dev)
                    log('attach physical stores:', sorted(physical), 'containers:', sorted(containers))
                    report['attached_physical_stores'] = sorted(physical)
                    report['attached_containers'] = sorted(containers)
                    if len(physical) == 1 and len(containers) <= 1:
                        store = physical.pop()
                        reference = next(iter(containers), None)
                    else:
                        notes.append('unexpected attach entities: physical=%r containers=%r'
                                     % (sorted(physical), sorted(containers)))
                    record('attach_entities_ok', store is not None, 'store=%r container=%r' % (store, reference))
                entry = None
                observed = 'none'
                if store is not None:
                    report['attached_store'] = store
                    report['attached_container_reference'] = reference
                    # Like seed-data-grow.py wait_for_container: query the synthesized APFS container
                    # disk when hdiutil published one, and bind to it by PhysicalStores == store.
                    deadline = time.monotonic() + 45
                    while time.monotonic() < deadline:
                        query = reference or store
                        listing = run(['diskutil', 'apfs', 'list', '-plist', query], timeout=60)
                        if listing['rc'] == 0:
                            try:
                                parsed = plistlib.loads(listing['stdout'].encode())
                            except Exception as exc:  # noqa: BLE001
                                observed = 'plist parse error %r' % (exc,)
                                time.sleep(0.5)
                                continue
                            containers_list = parsed.get('Containers', []) or []
                            phys_seen = [ps.get('DeviceIdentifier') for c in containers_list
                                         for ps in c.get('PhysicalStores', []) or []]
                            report['diskutil_last_query'] = {'query': query, 'rc': 0,
                                                             'containers': len(containers_list),
                                                             'physical_store_ids': phys_seen}
                            store_id = store.removeprefix('/dev/')
                            matches = [c for c in containers_list
                                       if any(ps.get('DeviceIdentifier') == store_id
                                              for ps in c.get('PhysicalStores', []) or [])]
                            observed = ('query=%s rc=0 containers=%d matching=%d physical_store_ids=%r'
                                        % (query, len(containers_list), len(matches), phys_seen))
                            if len(matches) == 1:
                                entry = matches[0]
                                break
                            if len(matches) > 1:
                                observed += ' (ambiguous: %s)' % [c.get('ContainerReference') for c in matches]
                                break
                            if len(containers_list) == 1:
                                # hdiutil -plist already associated this single container reference with
                                # our raw image's physical store; accept the sole container returned for it.
                                entry = containers_list[0]
                                report['diskutil_match_fallback'] = (
                                    'single container returned for hdiutil container reference %s '
                                    '(store %s); PhysicalStores=%r' % (query, store, phys_seen))
                                break
                        else:
                            observed = ('query=%s rc=%d: %s'
                                        % (query, listing['rc'], ((listing['stderr'] or '') + (listing['stdout'] or ''))[-400:]))
                        time.sleep(0.5)
                record('diskutil_container_found', entry is not None, observed)
                if entry is None:
                    notes.append('no APFS container published for store %r (reference %r): %s'
                                 % (store, reference, observed))
                    record('fsck_apfs_n_rc0', False, 'not run: no APFS container')
                else:
                    vols = []
                    for v in entry.get('Volumes', []) or []:
                        vols.append({
                            'device': v.get('DeviceIdentifier'),
                            'uuid': str(v.get('APFSVolumeUUID', '')),
                            'name': v.get('Name'),
                            'mount_point': v.get('MountPoint'),
                            'capacity_ceiling': v.get('CapacityCeiling'),
                            'capacity_free': v.get('CapacityFree'),
                        })
                    report['diskutil_apfs_list'] = {
                        'container_reference': entry.get('ContainerReference'),
                        'container_uuid': str(entry.get('APFSContainerUUID', '')),
                        'capacity_ceiling': entry.get('CapacityCeiling'),
                        'capacity_free': entry.get('CapacityFree'),
                        'volumes': vols,
                    }
                    log('diskutil apfs list:', json.dumps(report['diskutil_apfs_list']))
                    record('diskutil_container_uuid_kept',
                           str(entry.get('APFSContainerUUID', '')).upper() == str(CONTAINER_UUID).upper(),
                           entry.get('APFSContainerUUID'))
                    record('diskutil_volume_uuid_kept',
                           any(v['uuid'].upper() == str(VOLUME_UUID).upper() for v in vols),
                           [v['uuid'] for v in vols])
                    vol = next((v for v in vols if v['uuid'].upper() == str(VOLUME_UUID).upper()), None)
                    if vol is None or not vol.get('device'):
                        notes.append('volume with expected UUID not published; cannot fsck')
                        record('fsck_apfs_n_rc0', False, 'not run: expected volume not published')
                    else:
                        vpath = vol['device'] if vol['device'].startswith('/dev/') else '/dev/' + vol['device']
                        fs = run(['fsck_apfs', '-n', vpath], timeout=2400)
                        out = (fs['stdout'] or '') + (fs['stderr'] or '')
                        report['fsck_apfs_n'] = {'cmd': fs['cmd'], 'rc': fs['rc'], 'seconds': fs['seconds'],
                                                 'output_tail': out[-4000:]}
                        log('fsck_apfs -n', vpath, 'rc', fs['rc'], 'in', fs['seconds'], 's')
                        log(out[-2000:])
                        record('fsck_apfs_n_rc0', fs['rc'] == 0, fs['rc'])
            except Exception as exc:  # noqa: BLE001
                notes.append('disk verification exception: %r' % (exc,))
                log('disk verification exception:', repr(exc))
                record('disk_verification_exception', False, repr(exc))
            finally:
                if store:
                    det = run(['hdiutil', 'detach', store, '-force'], timeout=300)
                    report['hdiutil_detach_rc'] = det['rc']
                    log('hdiutil detach', store, 'rc', det['rc'])
                    record('hdiutil_detach_ok', det['rc'] == 0, det['rc'])
                    if det['rc'] != 0:
                        notes.append('hdiutil detach failed rc=%s: %s' % (det['rc'], det['stderr'][-500:]))

    report['checks'] = checks
    report['notes'] = notes
    # Strict: every recorded check must pass. A non-skipped run always records the disk checks,
    # so a missing diskutil container or skipped fsck makes ok=False.
    report['ok'] = bool(checks) and all(checks.values())
    report['seconds'] = round(time.monotonic() - started, 2)
    log('RESULT:', 'PASS' if report['ok'] else 'FAIL', 'checks=%d failed=%d' % (
        len(checks), sum(1 for v in checks.values() if not v)))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + '\n')
        log('report written:', args.report)
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
