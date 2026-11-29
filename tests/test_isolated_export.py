import copy
import io
import os
import struct

import pytest

import tifftools

DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')


def _good_single_path():
    return os.path.join(DATA_DIR, 'good_single.tif')


def _two_page_path(tmp_path):
    """Write a two-page tiff where both pages come from good_single.tif."""
    info = tifftools.read_tiff(_good_single_path())
    destpath = tmp_path / 'twopage.tif'
    tifftools.write_tiff(info['ifds'] + info['ifds'], str(destpath))
    return str(destpath)


def _strip_bytes(path, ifd):
    offsets = ifd['tags'][int(tifftools.Tag.StripOffsets)]['data']
    counts = ifd['tags'][int(tifftools.Tag.StripByteCounts)]['data']
    with open(path, 'rb') as src:
        data = src.read()
    return [data[offset:offset + count] for offset, count in zip(offsets, counts)]


def _patch_strip_offset(path, ifdIndex, stripIndex, newOffset):
    """Point one strip of one page of a tiff file at a new byte offset."""
    info = tifftools.read_tiff(path)
    taginfo = info['ifds'][ifdIndex]['tags'][int(tifftools.Tag.StripOffsets)]
    with open(path, 'r+b') as tiff:
        if 'offset' in taginfo:
            tiff.seek(taginfo['offset'] + 4 * stripIndex)
        else:
            tiff.seek(taginfo['datapos'] + 4 * stripIndex)
        tiff.write(struct.pack('<L', newOffset))
    return info


def _make_ifd(offset, tags):
    """Make a minimal ifd record for check_export_isolation."""
    return {
        'offset': offset,
        'tagcount': len(tags),
        'tags': tags,
    }


def _make_strip_tags(strips):
    """Make StripOffsets/StripByteCounts tag records from (offset, count)."""
    return {
        int(tifftools.Tag.StripOffsets): {
            'datatype': int(tifftools.Datatype.LONG),
            'count': len(strips),
            'datapos': 0,
            'data': [offset for offset, _count in strips],
        },
        int(tifftools.Tag.StripByteCounts): {
            'datatype': int(tifftools.Datatype.LONG),
            'count': len(strips),
            'datapos': 0,
            'data': [count for _offset, count in strips],
        },
    }


def test_dump_exclude_exportable(tmp_path):
    path = _two_page_path(tmp_path)
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=[1], dest=dest)
    assert result['status'] == 'exportable'
    assert result['message'] in dest.getvalue()
    # tiff_info is an alias and must agree
    dest2 = io.StringIO()
    result2 = tifftools.tiff_info(path, exclude=[1], dest=dest2)
    assert result2['message'] == result['message']


def test_concat_exclude_writes_kept_pages(tmp_path):
    path = _two_page_path(tmp_path)
    srcinfo = tifftools.read_tiff(path)
    destpath = tmp_path / 'out.tif'
    tifftools.tiff_concat([path], str(destpath), exclude=[1])
    destinfo = tifftools.read_tiff(str(destpath))
    assert len(destinfo['ifds']) == 1
    # pixel blocks are copied as original bytes in original order
    assert _strip_bytes(path, srcinfo['ifds'][0]) == _strip_bytes(
        str(destpath), destinfo['ifds'][0])


def test_concat_exclude_preserves_pixels_with_dedup_and_ifdsfirst(tmp_path):
    path = _two_page_path(tmp_path)
    srcinfo = tifftools.read_tiff(path)
    destpath = tmp_path / 'out.tif'
    tifftools.tiff_concat([path], str(destpath), exclude=[1], dedup=True, ifdsfirst=True)
    destinfo = tifftools.read_tiff(str(destpath))
    assert len(destinfo['ifds']) == 1
    assert _strip_bytes(path, srcinfo['ifds'][0]) == _strip_bytes(
        str(destpath), destinfo['ifds'][0])


def test_dump_exclude_overlap(tmp_path):
    path = _two_page_path(tmp_path)
    info = tifftools.read_tiff(path)
    excludedStrip = info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    _patch_strip_offset(path, 0, 0, excludedStrip + 5)
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=[1], dest=dest)
    assert result['status'] == 'overlap'
    assert result['keptIfdOffset'] == info['ifds'][0]['offset']
    assert result['excludedIfdOffset'] == info['ifds'][1]['offset']
    start, end = result['overlapRange']
    assert (start, end) == (excludedStrip + 5, excludedStrip + 72)
    assert '%d (0x%x)' % (info['ifds'][0]['offset'], info['ifds'][0]['offset']) in result['message']
    assert '%d (0x%x)' % (info['ifds'][1]['offset'], info['ifds'][1]['offset']) in result['message']
    assert '[%d, %d)' % (start, end) in result['message']


def test_concat_exclude_overlap_refuses(tmp_path):
    path = _two_page_path(tmp_path)
    info = tifftools.read_tiff(path)
    excludedStrip = info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    _patch_strip_offset(path, 0, 0, excludedStrip)
    # no output is created
    destpath = tmp_path / 'out.tif'
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(destpath), exclude=[1])
    assert 'overlap' in str(exc.value)
    assert not os.path.exists(destpath)
    # an existing output is left unchanged
    destpath.write_bytes(b'SENTINEL')
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(destpath), exclude=[1], overwrite=True)
    assert 'overlap' in str(exc.value)
    assert destpath.read_bytes() == b'SENTINEL'


def test_dump_and_concat_agree(tmp_path):
    path = _two_page_path(tmp_path)
    info = tifftools.read_tiff(path)
    excludedStrip = info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    _patch_strip_offset(path, 0, 0, excludedStrip)
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=[1], dest=dest)
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(tmp_path / 'out.tif'), exclude=[1])
    assert str(exc.value) == result['message']


def test_concat_exclude_rechecks_current_file(tmp_path):
    # The pre-check verdict does not carry over: the file is re-read and
    # re-judged when the copy is written.
    path = _two_page_path(tmp_path)
    dest = io.StringIO()
    assert tifftools.tiff_dump(path, exclude=[1], dest=dest)['status'] == 'exportable'
    info = tifftools.read_tiff(path)
    excludedStrip = info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    _patch_strip_offset(path, 0, 0, excludedStrip)
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(tmp_path / 'out.tif'), exclude=[1])
    assert 'overlap' in str(exc.value)


def test_exclude_bad_strip_offset_unverifiable(tmp_path):
    path = os.path.join(DATA_DIR, 'bad_strip_offset.tif')
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=[], dest=dest)
    assert result['status'] == 'unverifiable'
    assert 'out of bounds' in result['reason']
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(tmp_path / 'out.tif'), exclude=[])
    assert 'unverifiable' in str(exc.value)
    assert not os.path.exists(tmp_path / 'out.tif')


def test_exclude_mismatched_bytecounts_unverifiable(tmp_path):
    info = tifftools.read_tiff(_good_single_path())
    info['ifds'].append(copy.deepcopy(info['ifds'][0]))
    destpath = tmp_path / 'mismatched.tif'
    tifftools.write_tiff(info['ifds'], str(destpath))
    # corrupt the written file so the first page's strip offsets and byte
    # counts no longer pair up one-to-one
    written = tifftools.read_tiff(str(destpath))
    countsTag = written['ifds'][0]['tags'][int(tifftools.Tag.StripByteCounts)]
    with open(str(destpath), 'r+b') as tiff:
        tiff.seek(countsTag['datapos'] - 4)
        tiff.write(struct.pack('<L', 3))
    dest = io.StringIO()
    result = tifftools.tiff_dump(str(destpath), exclude=[1], dest=dest)
    assert result['status'] == 'unverifiable'
    assert 'do not correspond' in result['reason']


@pytest.mark.parametrize('exclude', [[2], [-1], ['notapage'], [0, 1]])
def test_exclude_unverifiable_pages(tmp_path, exclude):
    path = _two_page_path(tmp_path)
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=exclude, dest=dest)
    assert result['status'] == 'unverifiable'
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path], str(tmp_path / 'out.tif'), exclude=exclude)
    assert 'unverifiable' in str(exc.value)
    assert not os.path.exists(tmp_path / 'out.tif')


def test_exclude_truncated_unverifiable(tmp_path):
    data = open(_good_single_path(), 'rb').read()
    destpath = tmp_path / 'truncated.tif'
    destpath.write_bytes(data[:300])
    dest = io.StringIO()
    result = tifftools.tiff_dump(str(destpath), exclude=[], dest=dest)
    assert result['status'] == 'unverifiable'


def test_exclude_cyclic_unverifiable(tmp_path):
    data = bytearray(open(_good_single_path(), 'rb').read())
    info = tifftools.read_tiff(_good_single_path())
    nextPtr = info['ifds'][0]['offset'] + 2 + info['ifds'][0]['tagcount'] * 12
    struct.pack_into('<L', data, nextPtr, info['ifds'][0]['offset'])
    destpath = tmp_path / 'cyclic.tif'
    destpath.write_bytes(bytes(data))
    dest = io.StringIO()
    result = tifftools.tiff_dump(str(destpath), exclude=[], dest=dest)
    assert result['status'] == 'unverifiable'
    assert 'cyclic' in result['reason']


def test_exclude_unknown_datatype_unverifiable():
    path = os.path.join(DATA_DIR, 'bad_datatype.tif')
    dest = io.StringIO()
    result = tifftools.tiff_dump(path, exclude=[], dest=dest)
    assert result['status'] == 'unverifiable'
    assert 'unknown datatype' in result['reason']


def test_exclude_subifd_pixels_protected(tmp_path):
    # Build a file whose second page has a subdirectory, using the same
    # fixture style as test_write_tiff.py.
    info = tifftools.read_tiff(_good_single_path())
    page0 = info['ifds'][0]
    page1 = copy.deepcopy(page0)
    page1['tags'][int(tifftools.Tag.SubIFD)] = {'ifds': [[copy.deepcopy(page0)]]}
    destpath = tmp_path / 'subpages.tif'
    tifftools.write_tiff([page0, page1], str(destpath))
    written = tifftools.read_tiff(str(destpath))
    subifd = written['ifds'][1]['tags'][int(tifftools.Tag.SubIFD)]['ifds'][0][0]
    subStrip = subifd['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    # Point the first page at the excluded page's subdirectory's pixels
    _patch_strip_offset(str(destpath), 0, 0, subStrip + 5)
    dest = io.StringIO()
    result = tifftools.tiff_dump(str(destpath), exclude=[1], dest=dest)
    assert result['status'] == 'overlap'
    assert result['excludedIfdOffset'] == subifd['offset']


def test_exclude_removes_subifds_and_keeps_hierarchy(tmp_path):
    info = tifftools.read_tiff(_good_single_path())
    page0 = copy.deepcopy(info['ifds'][0])
    page1 = copy.deepcopy(info['ifds'][0])
    page1['tags'][int(tifftools.Tag.SubIFD)] = {'ifds': [[copy.deepcopy(info['ifds'][0])]]}
    destpath = tmp_path / 'subpages.tif'
    tifftools.write_tiff([page0, page1], str(destpath))
    outpath = tmp_path / 'out.tif'
    tifftools.tiff_concat([str(destpath)], str(outpath), exclude=[0])
    outinfo = tifftools.read_tiff(str(outpath))
    # the remaining page keeps its place in the hierarchy
    assert len(outinfo['ifds']) == 1
    assert len(outinfo['ifds'][0]['tags'][int(tifftools.Tag.SubIFD)]['ifds'][0]) == 1


def test_exclude_adjacent_and_zero_length_ranges():
    # kept page 0: record [8, 38), strip [100, 200)
    # excluded page 1: record [1000, 1030), strip [200, 300) touches the kept
    # strip; a zero-length strip never overlaps
    info = {
        'ifds': [
            _make_ifd(8, _make_strip_tags([(100, 100), (500, 0), (0, 0)])),
            _make_ifd(1000, _make_strip_tags([(200, 100)])),
        ],
        'size': 10000,
        'bigtiff': False,
    }
    result = tifftools.check_export_isolation(info, [1])
    assert result['status'] == 'exportable'
    # one byte of overlap is enough to refuse the export
    info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0] = 199
    result = tifftools.check_export_isolation(info, [1])
    assert result['status'] == 'overlap'
    assert result['overlapRange'] == (199, 200)


def test_exclude_external_tag_value_overlap():
    # a kept tag value stored outside of its directory record may not occupy
    # excluded pixel bytes either
    keptTags = _make_strip_tags([(400, 100)])
    keptTags[int(tifftools.Tag.ImageDescription)] = {
        'datatype': int(tifftools.Datatype.ASCII),
        'count': 50,
        'datapos': 0,
        'offset': 250,
        'data': 'x' * 49,
    }
    info = {
        'ifds': [
            _make_ifd(8, keptTags),
            _make_ifd(1000, _make_strip_tags([(200, 100)])),
        ],
        'size': 10000,
        'bigtiff': False,
    }
    result = tifftools.check_export_isolation(info, [1])
    assert result['status'] == 'overlap'
    assert result['overlapRange'] == (250, 300)
    assert result['keptIfdOffset'] == 8
    assert result['excludedIfdOffset'] == 1000


def test_exclude_directory_record_overlap():
    # an excluded strip may not cover a kept directory record
    info = {
        'ifds': [
            _make_ifd(8, _make_strip_tags([(400, 100)])),
            _make_ifd(1000, _make_strip_tags([(8, 30)])),
        ],
        'size': 10000,
        'bigtiff': False,
    }
    result = tifftools.check_export_isolation(info, [1])
    assert result['status'] == 'overlap'
    assert result['overlapRange'] == (8, 38)


def test_exclude_requires_single_source(tmp_path):
    path = _two_page_path(tmp_path)
    with pytest.raises(Exception) as exc:
        tifftools.tiff_concat([path, path], str(tmp_path / 'out.tif'), exclude=[1])
    assert 'exactly one source' in str(exc.value)


def test_concat_without_exclude_unchanged(tmp_path):
    # the default concat behavior is unchanged
    path = _good_single_path()
    destpath = tmp_path / 'out.tif'
    tifftools.tiff_concat([path, path], str(destpath))
    assert len(tifftools.read_tiff(str(destpath))['ifds']) == 2


def test_main_dump_and_concat_exclude(tmp_path, capsys):
    path = _two_page_path(tmp_path)
    tifftools.main(['dump', '--exclude', '1', path])
    captured = capsys.readouterr()
    assert 'exportable' in captured.out
    destpath = tmp_path / 'out.tif'
    tifftools.main(['concat', '--exclude', '1', path, str(destpath)])
    assert len(tifftools.read_tiff(str(destpath))['ifds']) == 1
    # an overlapping file is refused by the command as well
    info = tifftools.read_tiff(path)
    excludedStrip = info['ifds'][1]['tags'][int(tifftools.Tag.StripOffsets)]['data'][0]
    _patch_strip_offset(path, 0, 0, excludedStrip)
    tifftools.main(['dump', '--exclude', '1', path])
    captured = capsys.readouterr()
    assert 'overlap' in captured.out
    assert tifftools.main(['concat', '--exclude', '1', path, str(tmp_path / 'out2.tif')]) == 1
    assert not os.path.exists(tmp_path / 'out2.tif')
