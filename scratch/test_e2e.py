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


def raw_pixels(path, ifd, big_endian):
    off_tag = int(tifftools.Tag.StripOffsets) if int(tifftools.Tag.StripOffsets) in ifd['tags'] else int(tifftools.Tag.TileOffsets)
    offsets = ifd['tags'][off_tag]['data']
    counts_tag = int(tifftools.Tag.StripByteCounts) if int(tifftools.Tag.StripByteCounts) in ifd['tags'] else int(tifftools.Tag.TileByteCounts)
    counts = ifd['tags'][counts_tag]['data']
    bits = ifd['tags'][258]['data']
    width = bits[0] // 8
    data = open(path, 'rb').read()
    vals = []
    for off, cnt in zip(offsets, counts):
        block = data[off:off + cnt]
        if width == 2:
            vals += list(struct.unpack(('>' if big_endian else '<') + 'H' * (cnt // 2), block))
        else:
            vals += list(block)
    return vals


def expected_vals(bits, samples=2):
    n = 8 * 8
    vals = (list(range(samples)) * n)
    return [v % (65536 if bits == 16 else 256) for v in vals]


# 1. Round-trip all fixtures to both endiannesses, classic and bigtiff
for name in sorted(os.listdir(FIX)):
    src = os.path.join(FIX, name)
    srcinfo = tifftools.read_tiff(src)
    src_be = srcinfo['bigEndian']
    bits = srcinfo['ifds'][0]['tags'][258]['data'][0]
    exp = raw_pixels(src, srcinfo['ifds'][0], src_be)
    for out_be in (False, True):
        for bigtiff in (False, True):
            dst = os.path.join(OUT, f'{name}.to-{"be" if out_be else "le"}.{"bt" if bigtiff else "ct"}.tif')
            tifftools.write_tiff(tifftools.read_tiff(src), dst,
                                 bigEndian=out_be, bigtiff=bigtiff, allowExisting=True)
            dstinfo = tifftools.read_tiff(dst)
            check(dstinfo['bigEndian'] == out_be, f'{name} -> output endian {out_be}')
            check(dstinfo['bigtiff'] == bigtiff, f'{name} -> bigtiff {bigtiff}')
            got = raw_pixels(dst, dstinfo['ifds'][0], out_be)
            check(got == exp, f'{name} pixel values preserved -> {out_be}/{bigtiff}')
            # non-offset tag values preserved
            for tag in (256, 257, 258, 259, 262, 277, 339):
                check(dstinfo['ifds'][0]['tags'][tag]['data'] ==
                      srcinfo['ifds'][0]['tags'][tag]['data'],
                      f'{name} tag {tag} preserved')

print()
print('FAILURES:', len(failures))
sys.exit(1 if failures else 0)
