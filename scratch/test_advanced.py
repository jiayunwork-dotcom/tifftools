import copy
import io
import os
import struct
import sys

sys.path.insert(0, '/workspace')
sys.path.insert(0, '/workspace/scratch')
import conftest_shim  # noqa: F401
import tifftools

FIX = '/workspace/scratch/fixtures'
OUT = '/workspace/scratch/out'
os.makedirs(OUT, exist_ok=True)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print('FAIL:', msg)
    else:
        print('ok:', msg)


def off_tags(ifd):
    if int(tifftools.Tag.StripOffsets) in ifd['tags']:
        return int(tifftools.Tag.StripOffsets), int(tifftools.Tag.StripByteCounts)
    return int(tifftools.Tag.TileOffsets), int(tifftools.Tag.TileByteCounts)


def read_pixels(path, ifd, big_endian):
    otag, ctag = off_tags(ifd)
    offsets, counts = ifd['tags'][otag]['data'], ifd['tags'][ctag]['data']
    width = ifd['tags'][258]['data'][0] // 8
    data = open(path, 'rb').read()
    vals = []
    for off, cnt in zip(offsets, counts):
        block = data[off:off + cnt]
        if width == 2:
            vals += list(struct.unpack(('>' if big_endian else '<') + 'H' * (cnt // 2), block))
        else:
            vals += list(block)
    return vals


def walk(ifds, depth=0):
    for ifd in ifds:
        yield depth, ifd
        for ti in ifd['tags'].values():
            for sub in ti.get('ifds') or []:
                yield from walk(sub, depth + 1)


# --- 2. SubIFD hierarchy: build a file with a subdirectory, swap endianness
src = os.path.join(FIX, 'u16-le.tif')
info = tifftools.read_tiff(src)
page0 = info['ifds'][0]
page1 = copy.deepcopy(page0)
page1['tags'][int(tifftools.Tag.SubIFD)] = {'ifds': [[copy.deepcopy(page0)]]}
subpath = os.path.join(OUT, 'with_subifd_le.tif')
tifftools.write_tiff([page0, page1], subpath)
subinfo = tifftools.read_tiff(subpath)
for out_be in (False, True):
    dst = os.path.join(OUT, f'sub_to_{"be" if out_be else "le"}.tif')
    tifftools.write_tiff(tifftools.read_tiff(subpath), dst, bigEndian=out_be, allowExisting=True)
    dstinfo = tifftools.read_tiff(dst)
    check(dstinfo['bigEndian'] == out_be, f'subifd output endian {out_be}')
    # hierarchy preserved: 2 top pages, second has one subifd with one ifd
    check(len(dstinfo['ifds']) == 2, 'subifd: two top-level pages')
    sub = dstinfo['ifds'][1]['tags'][int(tifftools.Tag.SubIFD)]['ifds'][0]
    check(len(sub) == 1, 'subifd: one subdirectory retained')
    # every directory's pixel values preserved when read under output header
    srcinfo = tifftools.read_tiff(subpath)
    for (d1, sifd), (d2, difd) in zip(walk(srcinfo['ifds']), walk(dstinfo['ifds'])):
        check(d1 == d2, 'subifd: hierarchy depth preserved')
        svals = read_pixels(subpath, sifd, srcinfo['bigEndian'])
        dvals = read_pixels(dst, difd, out_be)
        check(svals == dvals, f'subifd: pixels preserved at depth {d1} -> {out_be}')
    # block order preserved: offsets ascending per directory as in source
    for (_, sifd), (_, difd) in zip(walk(srcinfo['ifds']), walk(dstinfo['ifds'])):
        sot, _ = off_tags(sifd)
        dot, _ = off_tags(difd)
        check(sifd['tags'][sot]['data'] == sorted(sifd['tags'][sot]['data']) or
              difd['tags'][dot]['data'] == sorted(difd['tags'][dot]['data']),
              'subifd: block ordering consistent')

# --- 3. ifdsFirst: planned block positions match actual bytes and pointers
for out_be in (False, True):
    for dedup in (False, True):
        dst = os.path.join(OUT, f'ifdsfirst_{"be" if out_be else "le"}_{dedup}.tif')
        tifftools.write_tiff(tifftools.read_tiff(subpath), dst, bigEndian=out_be,
                             ifdsFirst=True, dedup=dedup, allowExisting=True)
        dstinfo = tifftools.read_tiff(dst)  # parses => IFD pointers valid
        check(dstinfo['bigEndian'] == out_be, f'ifdsFirst endian {out_be} dedup {dedup}')
        raw = open(dst, 'rb').read()
        for depth, difd in walk(dstinfo['ifds']):
            dvals = read_pixels(dst, difd, out_be)
            svals = read_pixels(subpath,
                                list(walk(tifftools.read_tiff(subpath)['ifds']))[depth][1], False)
            check(dvals == svals, f'ifdsFirst pixels preserved depth {depth}')
            otag, ctag = off_tags(difd)
            for off, cnt in zip(difd['tags'][otag]['data'], difd['tags'][ctag]['data']):
                check(off + cnt <= len(raw), 'ifdsFirst: block lies within written file')

# --- 4. dedup: same source/output bytes share; different output bytes do not
# build a file with two identical 16-bit pages then swap
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
dup_path = os.path.join(OUT, 'dup_le.tif')
tifftools.write_tiff(info['ifds'] + info['ifds'], dup_path)
dst_dedup = os.path.join(OUT, 'dup_be_dedup.tif')
tifftools.write_tiff(tifftools.read_tiff(dup_path), dst_dedup, bigEndian=True,
                     dedup=True, allowExisting=True)
dst_nodedup = os.path.join(OUT, 'dup_be_nodedup.tif')
tifftools.write_tiff(tifftools.read_tiff(dup_path), dst_nodedup, bigEndian=True,
                     dedup=False, allowExisting=True)
di = tifftools.read_tiff(dst_dedup)
off0 = di['ifds'][0]['tags'][int(tifftools.Tag.StripOffsets)]['data']
off1 = di['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data']
check(off0 == off1, 'dedup: identical output blocks share offsets')
check(os.path.getsize(dst_dedup) < os.path.getsize(dst_nodedup),
      'dedup: swapped duplicate blocks actually save space')
# values still right
for i in (0, 1):
    check(read_pixels(dst_dedup, di['ifds'][i], True) ==
          read_pixels(dup_path, tifftools.read_tiff(dup_path)['ifds'][0], False),
          f'dedup: page {i} values preserved')

print()
print('FAILURES:', len(failures))
sys.exit(1 if failures else 0)
