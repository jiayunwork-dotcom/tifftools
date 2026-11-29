import copy
import os
import struct
import sys

sys.path.insert(0, '/workspace')
sys.path.insert(0, '/workspace/scratch')
import conftest_shim  # noqa: F401
import tifftools
from tifftools.exceptions import TifftoolsError

FIX = '/workspace/scratch/fixtures'
OUT = '/workspace/scratch/out_err'
import shutil
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(OUT, exist_ok=True)
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print('FAIL:', msg)
    else:
        print('ok:', msg)


def mutate_and_write(tag, value, expect_msg, out_be=True):
    """Mutate a tag on the 16-bit little-endian fixture and try to swap."""
    info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
    info['ifds'][0]['tags'][int(tag)] = {
        'datatype': tifftools.Datatype.SHORT, 'data': [value] if not isinstance(value, list) else value,
        'count': len(value) if isinstance(value, list) else 1}
    dst = os.path.join(OUT, f'bad_{int(tag)}_{value}.tif')
    if os.path.exists(dst):
        os.unlink(dst)
    try:
        tifftools.write_tiff(info, dst, bigEndian=out_be)
    except TifftoolsError as exc:
        check(expect_msg in str(exc), f'tag {tag}={value}: error mentions {expect_msg!r}: {exc}')
        check(not os.path.exists(dst), f'tag {tag}={value}: no output file created')
        return
    check(False, f'tag {tag}={value}: expected TifftoolsError')


# 5. Unsupported directories when swapping endianness
mutate_and_write(tifftools.Tag.Compression, 8, 'Compression')
mutate_and_write(tifftools.Tag.Predictor, 2, 'Predictor')
mutate_and_write(tifftools.Tag.FillOrder, 2, 'FillOrder')
mutate_and_write(tifftools.Tag.SampleFormat, [2, 2], 'SampleFormat')
# mixed / unsupported bits
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
info['ifds'][0]['tags'][int(tifftools.Tag.BitsPerSample)] = {
    'datatype': tifftools.Datatype.SHORT, 'data': [8, 16], 'count': 2}
dst = os.path.join(OUT, 'bad_mixedbits.tif')
try:
    tifftools.write_tiff(info, dst, bigEndian=True)
except TifftoolsError as exc:
    check('BitsPerSample' in str(exc), f'mixed bits error: {exc}')
    check(not os.path.exists(dst), 'mixed bits: no output created')
else:
    check(False, 'mixed bits: expected error')
# 32-bit samples rejected
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
info['ifds'][0]['tags'][int(tifftools.Tag.BitsPerSample)] = {
    'datatype': tifftools.Datatype.SHORT, 'data': [32, 32], 'count': 2}
try:
    tifftools.write_tiff(info, os.path.join(OUT, 'bad_32.tif'), bigEndian=True)
except TifftoolsError as exc:
    check('BitsPerSample' in str(exc), f'32-bit error: {exc}')
else:
    check(False, '32-bit: expected error')

# 6. Odd-length 16-bit block and out-of-bounds block
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
counts = info['ifds'][0]['tags'][int(tifftools.Tag.StripByteCounts)]
counts['data'][0] = counts['data'][0] + 1  # make first block odd
dst = os.path.join(OUT, 'bad_odd.tif')
try:
    tifftools.write_tiff(info, dst, bigEndian=True)
except TifftoolsError as exc:
    check('odd' in str(exc).lower(), f'odd block error: {exc}')
    check(not os.path.exists(dst), 'odd block: no output created')
else:
    check(False, 'odd block: expected error')

info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
offsets = info['ifds'][0]['tags'][int(tifftools.Tag.StripOffsets)]
offsets['data'][0] = info['size'] - 3  # extends past end
dst = os.path.join(OUT, 'bad_oob.tif')
try:
    tifftools.write_tiff(info, dst, bigEndian=True)
except TifftoolsError as exc:
    check('out of bounds' in str(exc), f'oob error: {exc}')
    check(not os.path.exists(dst), 'oob: no output created')
else:
    check(False, 'oob: expected error')

# existing destination must not be altered on failure
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
info['ifds'][0]['tags'][int(tifftools.Tag.Compression)] = {
    'datatype': tifftools.Datatype.SHORT, 'data': [8], 'count': 1}
dst = os.path.join(OUT, 'existing.tif')
open(dst, 'wb').write(b'SENTINEL')
try:
    tifftools.write_tiff(info, dst, bigEndian=True, allowExisting=True)
except TifftoolsError:
    check(open(dst, 'rb').read() == b'SENTINEL', 'existing file left unchanged on failure')
else:
    check(False, 'expected error with existing file')

# 7. Same-order pages follow the original rules (no swap, compressed is fine)
info = tifftools.read_tiff('/workspace/tests/data/good_single.tif')  # compression 8
dst = os.path.join(OUT, 'same_order.tif')
tifftools.write_tiff(info, dst)  # default: keep source little-endian
check(tifftools.read_tiff(dst)['bigEndian'] is False, 'same-order compressed page written')

# 8. Default endianness follows the first source directory (both CLI and lib)
le = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
be = tifftools.read_tiff(os.path.join(FIX, 'u16-be.tif'))
d1 = os.path.join(OUT, 'default_le_first.tif')
tifftools.write_tiff(le['ifds'] + be['ifds'], d1)
check(tifftools.read_tiff(d1)['bigEndian'] is False, 'default endian = first source (LE)')
d2 = os.path.join(OUT, 'default_be_first.tif')
tifftools.write_tiff(be['ifds'] + le['ifds'], d2)
check(tifftools.read_tiff(d2)['bigEndian'] is True, 'default endian = first source (BE)')

# multi-source concat with conflicting endianness and explicit output order
otag = int(tifftools.Tag.StripOffsets)
ctag = int(tifftools.Tag.StripByteCounts)
tifftools.tiff_concat(
    [os.path.join(FIX, 'u16-le.tif'), os.path.join(FIX, 'u16-be.tif')],
    os.path.join(OUT, 'concat_be.tif'), bigendian=True, overwrite=True)
def pixel_values(path, ifd, big_endian):
    o, c = ifd['tags'][otag]['data'], ifd['tags'][ctag]['data']
    raw = open(path, 'rb').read()
    out = []
    for off, cnt in zip(o, c):
        out += list(struct.unpack(('>' if big_endian else '<') + 'H' * (cnt // 2),
                                  raw[off:off + cnt]))
    return out


ci = tifftools.read_tiff(os.path.join(OUT, 'concat_be.tif'))
check(len(ci['ifds']) == 2, 'concat: both pages present')
concat_srcs = (os.path.join(FIX, 'u16-le.tif'), os.path.join(FIX, 'u16-be.tif'))
for idx, srcpath in enumerate(concat_srcs):
    si = tifftools.read_tiff(srcpath)
    check(pixel_values(srcpath, si['ifds'][0], si['bigEndian']) ==
          pixel_values(os.path.join(OUT, 'concat_be.tif'), ci['ifds'][idx], True),
          f'concat: page {idx} values preserved in BE output')

# 9. Same read_tiff result written twice, each endianness, interprets source order
src = os.path.join(FIX, 'u16-be.tif')
once = tifftools.read_tiff(src)
base_vals = pixel_values(src, once['ifds'][0], once['bigEndian'])
for out_be in (False, True):
    dst = os.path.join(OUT, f'twice_{out_be}.tif')
    tifftools.write_tiff(once, dst, bigEndian=out_be, allowExisting=True)
    di = tifftools.read_tiff(dst)
    check(pixel_values(dst, di['ifds'][0], out_be) == base_vals,
          f'repeated write to {out_be} uses original source order')
check(once['bigEndian'] is True and once['ifds'][0].get('sourceBigEndian') is True,
      'read_tiff result still records source endianness after writes')

# 10. Same source bytes referenced by directories of different widths
info = tifftools.read_tiff(os.path.join(FIX, 'u16-le.tif'))
wide = info['ifds'][0]
narrow = copy.deepcopy(wide)
# reinterpret the strip bytes as 8-bit samples (same offsets/counts)
narrow['tags'][258] = {'datatype': tifftools.Datatype.SHORT, 'data': [8], 'count': 1}
narrow['tags'][277] = {'datatype': tifftools.Datatype.SHORT, 'data': [1], 'count': 1}
narrow['tags'][339] = {'datatype': tifftools.Datatype.SHORT, 'data': [1], 'count': 1}
narrow['tags'][otag] = copy.deepcopy(wide['tags'][otag])
narrow['tags'][ctag] = copy.deepcopy(wide['tags'][ctag])
dst = os.path.join(OUT, 'two_widths_be.tif')
tifftools.write_tiff([wide, narrow], dst, bigEndian=True)
di = tifftools.read_tiff(dst)
# 16-bit page: swapped values equal original numeric values
le_src = os.path.join(FIX, 'u16-le.tif')
check(pixel_values(dst, di['ifds'][0], True) ==
      pixel_values(le_src, tifftools.read_tiff(le_src)['ifds'][0], False),
      'two-width: 16-bit directory values preserved')
# 8-bit page: raw source bytes preserved unchanged
rawd = open(dst, 'rb').read()
nvals = b''.join(rawd[off:off + cnt]
                 for off, cnt in zip(di['ifds'][1]['tags'][otag]['data'],
                                     di['ifds'][1]['tags'][ctag]['data']))
src_raw = open(le_src, 'rb').read()
src_ifd = tifftools.read_tiff(le_src)['ifds'][0]
first_off = src_ifd['tags'][otag]['data'][0]
first_cnt = src_ifd['tags'][ctag]['data'][0]
check(nvals[:first_cnt] == src_raw[first_off:first_off + first_cnt],
      'two-width: 8-bit directory keeps raw source bytes')

print()
print('FAILURES:', len(failures))
sys.exit(1 if failures else 0)
