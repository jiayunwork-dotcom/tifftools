import copy
import os
import shutil
import struct
import zlib

import pytest

import tifftools

from .test_isolated_export import _strip_bytes

DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
GOOD_SINGLE = os.path.join(DATA_DIR, 'good_single.tif')
Tag = tifftools.Tag


def _build_deflate_tiff(path, width=8, height=10, rows_per_strip=4,
                        samples_per_pixel=1, photometric=1, extra_samples=None,
                        big_endian=False, bigtiff=False, compression=8,
                        planar=1, predictor=None, fill_order=None,
                        sample_format=None, bits=None, pixel_seed=0):
    """Write a minimal tiff with zlib (Deflate) compressed strips."""
    bom = '>' if big_endian else '<'
    if bits is None:
        bits = [8] * samples_per_pixel
    rows = []
    for r in range(height):
        row = bytearray()
        for c in range(width):
            for s in range(samples_per_pixel):
                row.append((pixel_seed + r * 7 + c * 3 + s * 5) & 0xFF)
        rows.append(bytes(row))
    strip_count = (height + rows_per_strip - 1) // rows_per_strip
    strips = []
    for si in range(strip_count):
        raw = b''.join(rows[si * rows_per_strip:min(
            height, (si + 1) * rows_per_strip)])
        strips.append(zlib.compress(raw) if compression == 8 else raw)

    tag_specs = [
        (256, 4, 1, 'L', [width]),
        (257, 4, 1, 'L', [height]),
        (258, 3, len(bits), 'H', list(bits)),
        (259, 3, 1, 'H', [compression]),
        (262, 3, 1, 'H', [photometric]),
        (277, 3, 1, 'H', [samples_per_pixel]),
        (278, 4, 1, 'L', [rows_per_strip]),
        (284, 3, 1, 'H', [planar]),
        (273, 4, strip_count, 'L', None),
        (279, 4, strip_count, 'L', [len(s) for s in strips]),
    ]
    if fill_order is not None:
        tag_specs.append((266, 3, 1, 'H', [fill_order]))
    if predictor is not None:
        tag_specs.append((317, 3, 1, 'H', [predictor]))
    if extra_samples is not None:
        tag_specs.append((338, 3, len(extra_samples), 'H', list(extra_samples)))
    if sample_format is not None:
        tag_specs.append((339, 3, 1, 'H', [sample_format]))
    tag_specs.sort(key=lambda t: t[0])

    ptrpack = 'Q' if bigtiff else 'L'
    inline = 8 if bigtiff else 4
    header_size = 16 if bigtiff else 8
    entry_size = 20 if bigtiff else 12
    ifd_size = (8 if bigtiff else 2) + entry_size * len(tag_specs) + (
        8 if bigtiff else 4)
    cursor = header_size + ifd_size
    entries = []
    external = []
    strip_offset_position = None

    for tag, datatype, count, pack, values in tag_specs:
        payload = (struct.pack(bom + pack * count, *([0] * count))
                   if values is None else struct.pack(bom + pack * count, *values))
        if len(payload) <= inline:
            value_field = payload
        else:
            if cursor % 2:
                cursor += 1
            position = cursor
            value_field = struct.pack(bom + ptrpack, position)
            if tag == 273:
                strip_offset_position = position
            else:
                external.append((position, payload))
            cursor += len(payload)
        entries.append((tag, datatype, count, value_field))

    image_writes = []
    strip_offsets = []
    for strip in strips:
        if cursor % 2:
            cursor += 1
        strip_offsets.append(cursor)
        image_writes.append((cursor, strip))
        cursor += len(strip)

    blob = bytearray(b'\x00' * cursor)
    blob[0:2] = b'MM' if big_endian else b'II'
    if bigtiff:
        blob[2:16] = struct.pack(bom + 'HHHQ', 0x2B, 8, 0, header_size)
    else:
        blob[2:8] = struct.pack(bom + 'HL', 0x2A, header_size)
    ifd = struct.pack(bom + ('Q' if bigtiff else 'H'), len(entries))
    for tag, datatype, count, value_field in entries:
        value_field += b'\x00' * (inline - len(value_field))
        ifd += struct.pack(bom + 'HH' + ptrpack, tag, datatype, count)
        ifd += value_field
    ifd += struct.pack(bom + ptrpack, 0)
    blob[header_size:header_size + len(ifd)] = ifd
    for position, data in external + image_writes:
        blob[position:position + len(data)] = data
    offset_payload = struct.pack(bom + 'L' * strip_count, *strip_offsets)
    blob[strip_offset_position:strip_offset_position + len(offset_payload)] = \
        offset_payload
    with open(path, 'wb') as fptr:
        fptr.write(blob)


@pytest.fixture
def base_and_donor(tmp_path):
    base = str(tmp_path / 'base.tif')
    donor = str(tmp_path / 'donor.tif')
    _build_deflate_tiff(base, pixel_seed=0)
    _build_deflate_tiff(donor, pixel_seed=100)
    return base, donor


def test_replace_one_strip_library(base_and_donor):
    base, donor = base_and_donor
    base_info = tifftools.read_tiff(base)
    donor_info = tifftools.read_tiff(donor)
    before = _strip_bytes(base, base_info['ifds'][0])
    donor_strips = _strip_bytes(donor, donor_info['ifds'][0])
    out = base + '.out.tif'
    tifftools.tiff_set(base, out, strip_replacements=[(0, 1, donor, 0, 1)])
    out_info = tifftools.read_tiff(out)
    after = _strip_bytes(out, out_info['ifds'][0])
    assert after[1] == donor_strips[1]
    assert after[0] == before[0]
    assert after[2] == before[2]
    # only the replaced strip's byte count changes
    assert out_info['ifds'][0]['tags'][int(Tag.StripByteCounts)]['data'] == [
        len(before[0]), len(donor_strips[1]), len(before[2])]


def test_replace_via_write_tiff(base_and_donor):
    base, donor = base_and_donor
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = base + '.out.tif'
    tifftools.write_tiff(tifftools.read_tiff(base), out,
                         strip_replacements=[(0, 1, donor, 0, 1)])
    assert _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])[1] == \
        donor_strips[1]


@pytest.mark.parametrize('kwargs', ({}, {'dedup': True}, {'ifdsfirst': True},
                                    {'dedup': True, 'ifdsfirst': True}))
def test_replace_with_dedup_and_ifdsfirst(base_and_donor, kwargs):
    base, donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = base + '.out.tif'
    tifftools.tiff_set(base, out, strip_replacements=[(0, 1, donor, 0, 1)],
                       **kwargs)
    after = _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])
    assert after == [before[0], donor_strips[1], before[2]]


def test_replace_multiple_strips(base_and_donor):
    base, donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = base + '.out.tif'
    tifftools.tiff_set(base, out, strip_replacements=[
        (0, 0, donor, 0, 0), (0, 2, donor, 0, 2)])
    after = _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])
    assert after == [donor_strips[0], before[1], donor_strips[2]]


def test_replace_cross_endian_and_bigtiff(tmp_path, base_and_donor):
    base, _donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    for name, kw in (('be', {'big_endian': True}), ('big', {'bigtiff': True})):
        donor = str(tmp_path / ('donor-%s.tif' % name))
        _build_deflate_tiff(donor, pixel_seed=50, **kw)
        donor_strips = _strip_bytes(donor,
                                    tifftools.read_tiff(donor)['ifds'][0])
        out = str(tmp_path / ('out-%s.tif' % name))
        tifftools.write_tiff(tifftools.read_tiff(base), out,
                             strip_replacements=[(0, 1, donor, 0, 1)])
        after = _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])
        assert after[1] == donor_strips[1]
        assert after[0] == before[0]


def test_replace_multipage_top_level_only(tmp_path, base_and_donor):
    base, donor = base_and_donor
    multi = str(tmp_path / 'multi.tif')
    info = tifftools.read_tiff(base)
    tifftools.write_tiff(info['ifds'] + info['ifds'], multi)
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = str(tmp_path / 'out.tif')
    tifftools.tiff_set(multi, out, strip_replacements=[(1, 0, donor, 0, 0)])
    result = tifftools.read_tiff(out)
    assert len(result['ifds']) == 2
    assert _strip_bytes(out, result['ifds'][1])[0] == donor_strips[0]


def test_replace_write_back_to_source(base_and_donor):
    base, donor = base_and_donor
    work = base + '.work.tif'
    shutil.copy(base, work)
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    tifftools.tiff_set(work, overwrite=True,
                       strip_replacements=[(0, 1, donor, 0, 1)])
    assert _strip_bytes(work, tifftools.read_tiff(work)['ifds'][0])[1] == \
        donor_strips[1]


def test_replace_empty_items_is_ordinary_write(base_and_donor):
    base, _donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    out = base + '.out.tif'
    tifftools.write_tiff(tifftools.read_tiff(base), out, strip_replacements=[])
    assert _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0]) == before


def test_replace_cli(base_and_donor):
    base, donor = base_and_donor
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = base + '.out.tif'
    rc = tifftools.main(['set', base, out, '--replace-strip',
                         '0', '1', donor, '0', '1'])
    assert rc is None
    assert _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])[1] == \
        donor_strips[1]


def test_replace_cli_repeated(base_and_donor):
    base, donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    out = base + '.out.tif'
    rc = tifftools.main([
        'set', base, out,
        '--replace-strip', '0', '0', donor, '0', '0',
        '--replace-strip', '0', '2', donor, '0', '2'])
    assert rc is None
    after = _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])
    assert after == [donor_strips[0], before[1], donor_strips[2]]


def test_replace_cli_mutually_exclusive(base_and_donor):
    base, donor = base_and_donor
    with pytest.raises(SystemExit):
        tifftools.main([
            'set', base, base + '.x.tif',
            '--set', 'Orientation', '2',
            '--replace-strip', '0', '0', donor, '0', '0'])


def test_replace_duplicate_target_rejected(base_and_donor):
    base, donor = base_and_donor
    with pytest.raises(tifftools.TifftoolsError, match='more than once'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 1, donor, 0, 1), (0, 1, donor, 0, 0)])


@pytest.mark.parametrize(('items', 'fragment'), [
    ([(0, 99, None, 0, 0)], 'Strip 99'),
    ([(0, 0, None, 0, 99)], 'Donor strip 99'),
    ([(5, 0, None, 0, 0)], 'Page 5'),
    ([(0, 0, None, 5, 0)], 'Donor page 5'),
])
def test_replace_invalid_indices(base_and_donor, items, fragment):
    base, donor = base_and_donor
    items = [tuple(donor if v is None else v for v in item) for item in items]
    with pytest.raises(tifftools.TifftoolsError, match=fragment):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=items)


def test_replace_requires_deflate(tmp_path, base_and_donor):
    base, _donor = base_and_donor
    uncompressed = str(tmp_path / 'raw.tif')
    _build_deflate_tiff(uncompressed, compression=1, pixel_seed=3)
    with pytest.raises(tifftools.TifftoolsError, match='Compression'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 0, uncompressed, 0, 0)])


@pytest.mark.parametrize(('kw', 'fragment'), [
    ({'planar': 2, 'samples_per_pixel': 3}, 'PlanarConfig'),
    ({'predictor': 2}, 'Predictor'),
    ({'fill_order': 2}, 'FillOrder'),
    ({'sample_format': 2}, 'SampleFormat'),
    ({'bits': [16]}, 'BitsPerSample'),
])
def test_replace_rejects_invalid_page_forms(tmp_path, base_and_donor, kw,
                                            fragment):
    base, _donor = base_and_donor
    donor = str(tmp_path / 'bad.tif')
    _build_deflate_tiff(donor, pixel_seed=4, **kw)
    with pytest.raises(tifftools.TifftoolsError, match=fragment):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 0, donor, 0, 0)])


def test_replace_geometry_mismatch(tmp_path, base_and_donor):
    base, _donor = base_and_donor
    wide = str(tmp_path / 'wide.tif')
    _build_deflate_tiff(wide, width=10, pixel_seed=5)
    with pytest.raises(tifftools.TifftoolsError, match='ImageWidth'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 0, wide, 0, 0)])


def test_replace_rows_per_strip_mismatch(tmp_path, base_and_donor):
    base, _donor = base_and_donor
    other = str(tmp_path / 'rps.tif')
    _build_deflate_tiff(other, rows_per_strip=2, pixel_seed=5)
    with pytest.raises(tifftools.TifftoolsError, match='RowsPerStrip'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 0, other, 0, 0)])


def test_replace_extra_samples_mismatch(tmp_path, base_and_donor):
    base, _donor = base_and_donor
    rgba = str(tmp_path / 'rgba.tif')
    noextra = str(tmp_path / 'noextra.tif')
    _build_deflate_tiff(rgba, samples_per_pixel=2, extra_samples=[2],
                        pixel_seed=1)
    _build_deflate_tiff(noextra, samples_per_pixel=2, pixel_seed=2)
    with pytest.raises(tifftools.TifftoolsError, match='ExtraSamples'):
        tifftools.tiff_set(rgba, base + '.x.tif', strip_replacements=[
            (0, 0, noextra, 0, 0)])


def test_replace_missing_donor(base_and_donor):
    base, donor = base_and_donor
    missing = donor + '.missing'
    with pytest.raises(tifftools.TifftoolsError, match='Could not open'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            (0, 0, missing, 0, 0)])


def test_replace_exclusive_with_set_edits(base_and_donor):
    base, donor = base_and_donor
    with pytest.raises(tifftools.TifftoolsError, match='cannot be combined'):
        tifftools.tiff_set(base, base + '.x.tif',
                           setlist=[('Orientation', '2')],
                           strip_replacements=[(0, 0, donor, 0, 0)])
    with pytest.raises(tifftools.TifftoolsError, match='cannot be combined'):
        tifftools.tiff_set(base, base + '.y.tif', unset=['Orientation'],
                           strip_replacements=[(0, 0, donor, 0, 0)])


def test_replace_rejects_non_integer_and_malformed(base_and_donor):
    base, donor = base_and_donor
    with pytest.raises(tifftools.TifftoolsError, match='integers'):
        tifftools.tiff_set(base, base + '.x.tif', strip_replacements=[
            ('x', 0, donor, 0, 0)])
    with pytest.raises(tifftools.TifftoolsError, match='five-tuple'):
        tifftools.tiff_set(base, base + '.y.tif',
                           strip_replacements=[(0, 0, donor)])
    with pytest.raises(tifftools.TifftoolsError, match='integer'):
        tifftools.write_tiff(tifftools.read_tiff(base), base + '.z.tif',
                             strip_replacements=[(True, 0, donor, 0, 0)])


def test_replace_rejects_streams(tmp_path, base_and_donor):
    base, donor = base_and_donor
    import io
    with pytest.raises(tifftools.TifftoolsError, match='local output'):
        tifftools.write_tiff(tifftools.read_tiff(base), io.BytesIO(),
                             strip_replacements=[(0, 0, donor, 0, 0)])
    with pytest.raises(tifftools.TifftoolsError, match='local source'):
        tifftools.tiff_set('-', str(tmp_path / 'o.tif'),
                           strip_replacements=[(0, 0, donor, 0, 0)])


def test_replace_failure_leaves_existing_output_intact(base_and_donor):
    base, donor = base_and_donor
    work = base + '.work.tif'
    shutil.copy(base, work)
    before = open(work, 'rb').read()
    with pytest.raises(tifftools.TifftoolsError):
        tifftools.tiff_set(work, work, overwrite=True,
                           strip_replacements=[(0, 99, donor, 0, 0)])
    assert open(work, 'rb').read() == before


def test_replace_overwrite_guard(base_and_donor):
    base, donor = base_and_donor
    existing = base + '.exists.tif'
    shutil.copy(base, existing)
    with pytest.raises(tifftools.TifftoolsError, match='already exists'):
        tifftools.tiff_set(base, existing,
                           strip_replacements=[(0, 0, donor, 0, 0)])


def test_replace_self_donor(base_and_donor):
    base, _donor = base_and_donor
    before = _strip_bytes(base, tifftools.read_tiff(base)['ifds'][0])
    out = base + '.out.tif'
    tifftools.tiff_set(base, out, strip_replacements=[(0, 0, base, 0, 1)])
    after = _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])
    assert after[0] == before[1]
    assert after[1] == before[1]
    assert after[2] == before[2]


def test_replace_preserves_subdirectories(tmp_path, base_and_donor):
    base, donor = base_and_donor
    info = tifftools.read_tiff(base)
    info['ifds'][0]['tags'][int(Tag.SubIFD)] = {
        'ifds': [copy.deepcopy(info['ifds'])]}
    subpath = str(tmp_path / 'subifd.tif')
    tifftools.write_tiff(info, subpath)
    out = str(tmp_path / 'out.tif')
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    tifftools.tiff_set(subpath, out,
                       strip_replacements=[(0, 1, donor, 0, 1)])
    result = tifftools.read_tiff(out)
    assert int(Tag.SubIFD) in result['ifds'][0]['tags']
    assert _strip_bytes(out, result['ifds'][0])[1] == donor_strips[1]


def test_replace_uses_opened_file_contents(tmp_path, base_and_donor):
    base, donor = base_and_donor
    donor_orig = str(tmp_path / 'donor_orig.tif')
    replacement = str(tmp_path / 'replacement.tif')
    shutil.copy(donor, donor_orig)
    _build_deflate_tiff(replacement, compression=1, pixel_seed=9)
    donor_strips = _strip_bytes(donor, tifftools.read_tiff(donor)['ifds'][0])
    import builtins
    import tifftools.tifftools as ttmod
    real_open = builtins.open
    state = {'swapped': False}

    class SwappingOpen:
        def __call__(self, *args, **kwargs):
            if (not state['swapped'] and args and args[0] == donor
                    and 'rb' in args[1]):
                os.replace(replacement, donor)
                state['swapped'] = True
                return real_open(donor_orig, *args[1:], **kwargs)
            return real_open(*args, **kwargs)

    ttmod.open = SwappingOpen()
    try:
        out = str(tmp_path / 'out.tif')
        tifftools.tiff_set(base, out,
                           strip_replacements=[(0, 1, donor, 0, 1)])
    finally:
        ttmod.open = real_open
    assert _strip_bytes(out, tifftools.read_tiff(out)['ifds'][0])[1] == \
        donor_strips[1]


def test_replace_rejects_out_of_bounds_strip(tmp_path, base_and_donor):
    base, donor = base_and_donor
    bad = str(tmp_path / 'bad.tif')
    shutil.copy(donor, bad)
    info = tifftools.read_tiff(bad)
    offsets = list(info['ifds'][0]['tags'][int(Tag.StripOffsets)]['data'])
    taginfo = info['ifds'][0]['tags'][int(Tag.StripOffsets)]
    offsets[1] = info['size'] - 5
    raw = bytearray(open(bad, 'rb').read())
    payload = struct.pack('<' + 'L' * len(offsets), *offsets)
    raw[taginfo['offset']:taginfo['offset'] + len(payload)] = payload
    open(bad, 'wb').write(raw)
    with pytest.raises(tifftools.TifftoolsError, match='outside of the file'):
        tifftools.tiff_set(base, str(tmp_path / 'o.tif'),
                           strip_replacements=[(0, 0, bad, 0, 1)])


def test_replace_rejects_tiled_page(tmp_path, base_and_donor):
    base, donor = base_and_donor
    tiled = str(tmp_path / 'tiled.tif')
    shutil.copy(donor, tiled)
    info = tifftools.read_tiff(tiled)
    tags = info['ifds'][0]['tags']
    tags[int(Tag.TileOffsets)] = tags[int(Tag.StripOffsets)].copy()
    tags[int(Tag.TileByteCounts)] = tags[int(Tag.StripByteCounts)].copy()
    tifftools.write_tiff(info, tiled, allowExisting=True)
    with pytest.raises(tifftools.TifftoolsError, match='tiled pages'):
        tifftools.tiff_set(base, str(tmp_path / 'o.tif'),
                           strip_replacements=[(0, 0, tiled, 0, 0)])


def test_good_single_fixture_is_eligible():
    # The committed local fixture must satisfy every strip-page requirement.
    info = tifftools.read_tiff(GOOD_SINGLE)
    tifftools.tifftools._validate_strip_page(info, 0)
