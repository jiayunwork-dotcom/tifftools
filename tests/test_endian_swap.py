import copy
import io
import os
import struct

import pytest

import tifftools

DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
PIXEL_COPY_CHUNKSIZE = 1024 ** 2


def _build_tiff(path, big_endian, bigtiff, width, height, bits, samples,
                rows_per_strip=None, tiles=None, subifd=False):
    """
    Build a minimal uncompressed TIFF (or BigTIFF) with known pixel values.

    The same pixel values are always used; their on-disk encoding follows the
    requested byte order.  Optionally emits multiple strips, tiles, or a
    subdirectory (SubIFD) that references its own copy of the pixels.

    :returns: the list of numeric pixel sample values in raster order.
    """
    bom = '>' if big_endian else '<'
    sample_width = bits // 8
    values = [v % (65536 if bits == 16 else 256)
              for v in (list(range(samples)) * (width * height))]
    if bits == 16:
        pixels = b''.join(struct.pack(bom + 'H', v) for v in values)
    else:
        pixels = bytes(values)
    if tiles:
        tw, th = tiles
        ntx = (width + tw - 1) // tw
        nty = (height + th - 1) // th
        nblocks = ntx * nty
        block_sizes = [tw * th * samples * sample_width] * nblocks
        offsets_tag, counts_tag = 324, 325
    else:
        rows_per_strip = rows_per_strip or height
        nblocks = max(1, (height + rows_per_strip - 1) // rows_per_strip)
        block_sizes = []
        for block in range(nblocks):
            rows = min(rows_per_strip, height - block * rows_per_strip)
            block_sizes.append(width * samples * sample_width * rows)
        offsets_tag, counts_tag = 273, 279
    ptrsize = 8 if bigtiff else 4
    headerlen = 16 if bigtiff else 8
    tags = [
        (256, 4, 1, [width]),
        (257, 4, 1, [height]),
        (258, 3, samples, [bits] * samples),
        (259, 3, 1, [1]),                       # Compression = None
        (262, 3, 1, [1]),
        (277, 3, 1, [samples]),
        (278, 3, 1, [th if tiles else rows_per_strip]),
        (339, 3, samples, [1] * samples),       # SampleFormat = unsigned
        (offsets_tag, 16 if bigtiff else 4, nblocks, [0] * nblocks),
        (counts_tag, 16 if bigtiff else 4, nblocks, list(block_sizes)),
    ]
    if tiles:
        tags += [(322, 3, 1, [tw]), (323, 3, 1, [th])]
    if subifd:
        tags.append((330, 18 if bigtiff else 13, 1, ['SUBIFD']))
    tags.sort()
    pixel_offsets = []
    pos = headerlen
    for block_bytes in block_sizes:
        pixel_offsets.append(pos)
        pos += block_bytes

    def raw_for(datatype, vals):
        if datatype == 3:
            return struct.pack(bom + 'H' * len(vals), *vals)
        if datatype == 4:
            return struct.pack(bom + 'L' * len(vals), *vals)
        return struct.pack(bom + 'Q' * len(vals), *vals)

    # Pre-serialize any values too large to fit inline, and lay the file out
    # as header, pixels, external values, (sub IFD), main IFD so every offset
    # is known before any IFD is emitted.
    external_parts = []
    external_pos = pos
    external_locations = {}
    for idx, (tag, datatype, count, vals) in enumerate(tags):
        if vals == ['SUBIFD']:
            continue
        if tag == offsets_tag:
            vals, datatype = list(pixel_offsets), 16 if bigtiff else 4
        elif tag == counts_tag:
            vals, datatype = list(block_sizes), 16 if bigtiff else 4
        raw = raw_for(datatype, vals)
        if len(raw) > ptrsize:
            external_locations[tag] = external_pos
            external_parts.append(raw)
            external_pos += len(raw)
    # Layout: header, pixels, external values, main IFD, sub IFD.  The header
    # points at the main IFD, which references the sub IFD through its SubIFD
    # tag (330).  The sub IFD offset is filled in once the main IFD's actual
    # length is known, since it may contain fewer entries.
    main_offset = external_pos
    sub_offset = None

    def build_ifd(tag_list, next_off, include_subifd=True):
        entry_count = sum(
            1 for entry in tag_list if include_subifd or entry[3] != ['SUBIFD'])
        record = struct.pack(bom + ('Q' if bigtiff else 'H'), entry_count)
        for idx, (tag, datatype, count, vals) in enumerate(tag_list):
            if vals == ['SUBIFD']:
                if not include_subifd:
                    continue
                vals, datatype, count = [sub_offset], 18 if bigtiff else 13, 1
            elif tag == offsets_tag:
                vals, datatype, count = list(pixel_offsets), 16 if bigtiff else 4, nblocks
            elif tag == counts_tag:
                vals, datatype, count = list(block_sizes), 16 if bigtiff else 4, nblocks
            raw = raw_for(datatype, vals)
            if tag in external_locations:
                value_field = struct.pack(
                    bom + ('Q' if bigtiff else 'L'), external_locations[tag])
            else:
                value_field = raw + b'\x00' * (ptrsize - len(raw))
            record += struct.pack(
                bom + 'HH' + ('Q' if bigtiff else 'L'), tag, datatype, count) + value_field
        record += struct.pack(bom + ('Q' if bigtiff else 'L'), next_off)
        return record

    blob = bytearray()
    if bigtiff:
        blob += (b'MM' if big_endian else b'II') + struct.pack(
            bom + 'HHHQ', 0x2B, 8, 0, main_offset)
    else:
        blob += (b'MM' if big_endian else b'II') + struct.pack(
            bom + 'HL', 0x2A, main_offset)
    cursor = 0
    for block_bytes in block_sizes:
        blob += pixels[cursor:cursor + block_bytes]
        cursor += block_bytes
    for part in external_parts:
        blob += part
    if subifd:
        # Resolve the sub IFD offset from the main IFD's actual length, then
        # rebuild the main IFD so its SubIFD tag carries the right pointer.
        sub_offset = 0
        main_length = len(build_ifd(tags, 0, include_subifd=True))
        sub_offset = main_offset + main_length
    blob += build_ifd(tags, 0, include_subifd=True)
    if subifd:
        blob += build_ifd(tags, 0, include_subifd=False)
    with open(path, 'wb') as fptr:
        fptr.write(blob)
    return values


def _offset_tags(ifd):
    if int(tifftools.Tag.StripOffsets) in ifd['tags']:
        return int(tifftools.Tag.StripOffsets), int(tifftools.Tag.StripByteCounts)
    return int(tifftools.Tag.TileOffsets), int(tifftools.Tag.TileByteCounts)


def _pixel_values(path, ifd, big_endian):
    """Read pixel blocks back, interpreting 16-bit samples under big_endian."""
    offsets_tag, counts_tag = _offset_tags(ifd)
    bits = ifd['tags'][int(tifftools.Tag.BitsPerSample)]['data'][0]
    raw = open(path, 'rb').read()
    values = []
    for offset, count in zip(ifd['tags'][offsets_tag]['data'],
                             ifd['tags'][counts_tag]['data']):
        block = raw[offset:offset + count]
        if bits == 16:
            values += list(struct.unpack(
                ('>' if big_endian else '<') + 'H' * (count // 2), block))
        else:
            values += list(block)
    return values


def _iter_ifds(ifds, depth=0):
    for ifd in ifds:
        yield depth, ifd
        for taginfo in ifd['tags'].values():
            for subifd in taginfo.get('ifds') or []:
                yield from _iter_ifds(subifd, depth + 1)


@pytest.mark.parametrize('source_endian', [False, True])
@pytest.mark.parametrize('target_endian', [False, True])
@pytest.mark.parametrize('bigtiff', [False, True])
def test_swap_preserves_16bit_strip_values(
        tmp_path, source_endian, target_endian, bigtiff):
    src = str(tmp_path / 'src.tif')
    expected = _build_tiff(
        src, source_endian, False, 8, 8, 16, 2, rows_per_strip=4)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst,
                         bigEndian=target_endian, bigtiff=bigtiff)
    info = tifftools.read_tiff(dst)
    assert info['bigEndian'] is target_endian
    assert info['bigtiff'] is bigtiff
    assert _pixel_values(dst, info['ifds'][0], target_endian) == expected


@pytest.mark.parametrize('source_endian', [False, True])
def test_swap_preserves_16bit_tile_values(tmp_path, source_endian):
    src = str(tmp_path / 'src.tif')
    expected = _build_tiff(
        src, source_endian, False, 8, 8, 16, 1, tiles=(8, 4))
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=not source_endian)
    info = tifftools.read_tiff(dst)
    assert _pixel_values(dst, info['ifds'][0], not source_endian) == expected


def test_8bit_pixel_bytes_unchanged(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 8, 1)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True)
    srcinfo, dstinfo = tifftools.read_tiff(src), tifftools.read_tiff(dst)
    s_tag, s_count = _offset_tags(srcinfo['ifds'][0])
    d_tag, d_count = _offset_tags(dstinfo['ifds'][0])
    raw_src = open(src, 'rb').read()
    raw_dst = open(dst, 'rb').read()
    src_bytes = b''.join(
        raw_src[o:o + c] for o, c in zip(
            srcinfo['ifds'][0]['tags'][s_tag]['data'],
            srcinfo['ifds'][0]['tags'][s_count]['data']))
    dst_bytes = b''.join(
        raw_dst[o:o + c] for o, c in zip(
            dstinfo['ifds'][0]['tags'][d_tag]['data'],
            dstinfo['ifds'][0]['tags'][d_count]['data']))
    assert src_bytes == dst_bytes


def test_non_offset_tags_and_block_order_preserved(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 2, rows_per_strip=4)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True)
    srcinfo, dstinfo = tifftools.read_tiff(src), tifftools.read_tiff(dst)
    for tag in (256, 257, 258, 259, 262, 277, 278, 339):
        assert (srcinfo['ifds'][0]['tags'][tag]['data'] ==
                dstinfo['ifds'][0]['tags'][tag]['data'])
    s_tag, _ = _offset_tags(srcinfo['ifds'][0])
    d_tag, _ = _offset_tags(dstinfo['ifds'][0])
    src_offsets = srcinfo['ifds'][0]['tags'][s_tag]['data']
    dst_offsets = dstinfo['ifds'][0]['tags'][d_tag]['data']
    # blocks stay in the same ascending order even though their bytes moved
    assert dst_offsets == sorted(dst_offsets)
    assert len(dst_offsets) == len(src_offsets)


def test_default_endian_follows_first_source(tmp_path):
    little = str(tmp_path / 'le.tif')
    big = str(tmp_path / 'be.tif')
    _build_tiff(little, False, False, 8, 8, 16, 1)
    _build_tiff(big, True, False, 8, 8, 16, 1)
    le_info = tifftools.read_tiff(little)
    be_info = tifftools.read_tiff(big)
    first_le = str(tmp_path / 'first_le.tif')
    first_be = str(tmp_path / 'first_be.tif')
    tifftools.write_tiff(le_info['ifds'] + be_info['ifds'], first_le)
    tifftools.write_tiff(be_info['ifds'] + le_info['ifds'], first_be)
    assert tifftools.read_tiff(first_le)['bigEndian'] is False
    assert tifftools.read_tiff(first_be)['bigEndian'] is True


def test_subifd_hierarchy_swapped(tmp_path):
    src = str(tmp_path / 'src.tif')
    expected = _build_tiff(src, False, False, 8, 8, 16, 1, subifd=True)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True)
    srcinfo, dstinfo = tifftools.read_tiff(src), tifftools.read_tiff(dst)
    src_levels = list(_iter_ifds(srcinfo['ifds']))
    dst_levels = list(_iter_ifds(dstinfo['ifds']))
    assert [depth for depth, _ in dst_levels] == [depth for depth, _ in src_levels]
    subifd_tag = int(tifftools.Tag.SubIFD)
    assert len(dstinfo['ifds'][0]['tags'][subifd_tag]['ifds'][0]) == 1
    for (_, s_ifd), (_, d_ifd) in zip(src_levels, dst_levels):
        assert _pixel_values(src, s_ifd, False) == expected
        assert _pixel_values(dst, d_ifd, True) == expected


@pytest.mark.parametrize(('tag', 'value', 'fragment'), [
    (tifftools.Tag.Predictor, 2, 'Predictor'),
    (tifftools.Tag.FillOrder, 2, 'FillOrder'),
    (tifftools.Tag.SampleFormat, [2], 'SampleFormat'),
])
def test_unsupported_directory_raises_before_output(
        tmp_path, tag, value, fragment):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1)
    info = tifftools.read_tiff(src)
    info['ifds'][0]['tags'][int(tag)] = {
        'datatype': tifftools.Datatype.SHORT,
        'data': list(value) if isinstance(value, (list, tuple)) else [value],
    }
    dst = str(tmp_path / 'dst.tif')
    with pytest.raises(tifftools.TifftoolsError) as exc:
        tifftools.write_tiff(info, dst, bigEndian=True)
    assert fragment in str(exc.value)
    assert not os.path.exists(dst)


def test_compressed_directory_cannot_be_swapped(tmp_path):
    # good_single.tif uses AdobeDeflate (Compression=8)
    src = os.path.join(DATA_DIR, 'good_single.tif')
    dst = str(tmp_path / 'dst.tif')
    with pytest.raises(tifftools.TifftoolsError) as exc:
        tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True)
    assert 'Compression' in str(exc.value)
    assert not os.path.exists(dst)
    # the same compressed directory is still fine when the order is unchanged
    same = str(tmp_path / 'same.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), same)
    assert tifftools.read_tiff(same)['bigEndian'] is False


@pytest.mark.parametrize('bits', [[8, 16], [32, 32]])
def test_unsupported_bits_per_sample(tmp_path, bits):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 2)
    info = tifftools.read_tiff(src)
    info['ifds'][0]['tags'][int(tifftools.Tag.BitsPerSample)] = {
        'datatype': tifftools.Datatype.SHORT, 'data': list(bits)}
    dst = str(tmp_path / 'dst.tif')
    with pytest.raises(tifftools.TifftoolsError) as exc:
        tifftools.write_tiff(info, dst, bigEndian=True)
    assert 'BitsPerSample' in str(exc.value)
    assert not os.path.exists(dst)


def test_odd_and_out_of_bounds_blocks_rejected(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1, rows_per_strip=4)
    # odd byte length on a 16-bit block
    info = tifftools.read_tiff(src)
    counts_tag = int(tifftools.Tag.StripByteCounts)
    info['ifds'][0]['tags'][counts_tag]['data'][0] += 1
    odd_dst = str(tmp_path / 'odd.tif')
    with pytest.raises(tifftools.TifftoolsError) as exc:
        tifftools.write_tiff(info, odd_dst, bigEndian=True)
    assert 'odd' in str(exc.value).lower()
    assert not os.path.exists(odd_dst)
    # block extending past the end of the source file
    info = tifftools.read_tiff(src)
    offsets_tag = int(tifftools.Tag.StripOffsets)
    info['ifds'][0]['tags'][offsets_tag]['data'][0] = info['size'] - 3
    oob_dst = str(tmp_path / 'oob.tif')
    with pytest.raises(tifftools.TifftoolsError) as exc:
        tifftools.write_tiff(info, oob_dst, bigEndian=True)
    assert 'out of bounds' in str(exc.value)
    assert not os.path.exists(oob_dst)


def test_existing_output_left_unchanged_on_failure(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1)
    info = tifftools.read_tiff(src)
    info['ifds'][0]['tags'][int(tifftools.Tag.Compression)] = {
        'datatype': tifftools.Datatype.SHORT, 'data': [8]}
    dst = str(tmp_path / 'dst.tif')
    with open(dst, 'wb') as fptr:
        fptr.write(b'SENTINEL')
    with pytest.raises(tifftools.TifftoolsError):
        tifftools.write_tiff(info, dst, bigEndian=True, allowExisting=True)
    assert open(dst, 'rb').read() == b'SENTINEL'


def test_ifdsfirst_layout_matches_pointers(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 2, rows_per_strip=4, subifd=True)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True,
                         ifdsFirst=True)
    # read_tiff succeeds only if every IFD pointer resolves to a real IFD
    info = tifftools.read_tiff(dst)
    raw = open(dst, 'rb').read()
    for _, ifd in _iter_ifds(info['ifds']):
        offsets_tag, counts_tag = _offset_tags(ifd)
        for offset, count in zip(ifd['tags'][offsets_tag]['data'],
                                 ifd['tags'][counts_tag]['data']):
            assert offset + count <= len(raw)
        assert _pixel_values(dst, ifd, True) == _pixel_values(
            src, tifftools.read_tiff(src)['ifds'][0], False)


def test_dedup_shares_identical_output_blocks(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1)
    info = tifftools.read_tiff(src)
    duplicated = str(tmp_path / 'dup.tif')
    tifftools.write_tiff(info['ifds'] + info['ifds'], duplicated)
    dedup_dst = str(tmp_path / 'dedup.tif')
    plain_dst = str(tmp_path / 'plain.tif')
    tifftools.write_tiff(tifftools.read_tiff(duplicated), dedup_dst,
                         bigEndian=True, dedup=True)
    tifftools.write_tiff(tifftools.read_tiff(duplicated), plain_dst,
                         bigEndian=True, dedup=False)
    dedup_info = tifftools.read_tiff(dedup_dst)
    offsets_tag = int(tifftools.Tag.StripOffsets)
    assert (dedup_info['ifds'][0]['tags'][offsets_tag]['data'] ==
            dedup_info['ifds'][1]['tags'][offsets_tag]['data'])
    assert os.path.getsize(dedup_dst) < os.path.getsize(plain_dst)
    for ifd in dedup_info['ifds']:
        assert _pixel_values(dedup_dst, ifd, True) == _pixel_values(
            src, info['ifds'][0], False)


def test_same_source_bytes_different_widths(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1)
    info = tifftools.read_tiff(src)
    wide = info['ifds'][0]
    narrow = copy.deepcopy(wide)
    narrow['tags'][int(tifftools.Tag.BitsPerSample)] = {
        'datatype': tifftools.Datatype.SHORT, 'data': [8]}
    narrow['tags'][int(tifftools.Tag.SamplesPerPixel)] = {
        'datatype': tifftools.Datatype.SHORT, 'data': [1]}
    # the narrow directory references the exact same source bytes
    dst = str(tmp_path / 'widths.tif')
    tifftools.write_tiff([wide, narrow], dst, bigEndian=True)
    result = tifftools.read_tiff(dst)
    # 16-bit directory: numeric values are preserved by byte swapping
    assert _pixel_values(dst, result['ifds'][0], True) == _pixel_values(
        src, info['ifds'][0], False)
    # 8-bit directory: the original source bytes are copied verbatim
    offsets_tag, counts_tag = _offset_tags(result['ifds'][1])
    raw_dst = open(dst, 'rb').read()
    raw_src = open(src, 'rb').read()
    src_offsets_tag = int(tifftools.Tag.StripOffsets)
    src_counts_tag = int(tifftools.Tag.StripByteCounts)
    src_offset = info['ifds'][0]['tags'][src_offsets_tag]['data'][0]
    src_count = info['ifds'][0]['tags'][src_counts_tag]['data'][0]
    dst_block = b''.join(
        raw_dst[o:o + c] for o, c in zip(
            result['ifds'][1]['tags'][offsets_tag]['data'],
            result['ifds'][1]['tags'][counts_tag]['data']))
    assert dst_block[:src_count] == raw_src[src_offset:src_offset + src_count]


def test_repeated_write_uses_original_source_order(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, True, False, 8, 8, 16, 1)
    once = tifftools.read_tiff(src)
    expected = _pixel_values(src, once['ifds'][0], True)
    for target_endian in (False, True):
        dst = str(tmp_path / ('%s.tif' % target_endian))
        tifftools.write_tiff(once, dst, bigEndian=target_endian, allowExisting=True)
        info = tifftools.read_tiff(dst)
        assert _pixel_values(dst, info['ifds'][0], target_endian) == expected
    assert once['ifds'][0].get('sourceBigEndian') is True


def test_cli_flags_and_failure_exit_code(tmp_path):
    src = str(tmp_path / 'src.tif')
    _build_tiff(src, False, False, 8, 8, 16, 1)
    be_dst = str(tmp_path / 'be.tif')
    le_dst = str(tmp_path / 'le.tif')
    assert tifftools.main(['concat', '--bigendian', src, be_dst]) is None
    assert tifftools.main(['concat', '-L', src, le_dst]) is None
    assert tifftools.read_tiff(be_dst)['bigEndian'] is True
    assert tifftools.read_tiff(le_dst)['bigEndian'] is False
    compressed = os.path.join(DATA_DIR, 'good_single.tif')
    fail_dst = str(tmp_path / 'fail.tif')
    assert tifftools.main(['concat', '-B', compressed, fail_dst]) == 1
    assert not os.path.exists(fail_dst)


def test_pixel_reads_are_chunked(tmp_path, monkeypatch):
    src = str(tmp_path / 'src.tif')
    # two mebibytes of 16-bit pixels across several strips
    _build_tiff(src, False, False, 1024, 1024, 16, 1, rows_per_strip=256)
    max_read = 0
    import builtins

    real_open = builtins.open

    class TrackingFileIO(io.FileIO):
        def readinto(self, buffer):
            nonlocal max_read
            max_read = max(max_read, len(buffer))
            return super().readinto(buffer)

    def tracking_open(file, mode='rb', *args, **kwargs):
        if 'rb' in mode and str(file) == src:
            return io.BufferedReader(TrackingFileIO(file))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', tracking_open)
    dst = str(tmp_path / 'dst.tif')
    tifftools.write_tiff(tifftools.read_tiff(src), dst, bigEndian=True,
                         ifdsFirst=True, dedup=True)
    assert 0 < max_read <= PIXEL_COPY_CHUNKSIZE
