#!/usr/bin/env python3

import functools
import hashlib
import logging
import os
import shutil
import struct
import tempfile

from .constants import Datatype, Tag, get_or_create_tag
from .exceptions import MustBeBigTiffError, TifftoolsError
from .path_or_fobj import OpenPathOrFobj, is_filelike_object

logger = logging.getLogger(__name__)

_DEDUP_HASH_METHOD = 'sha1'
# Pixel data is read in chunks no larger than one mebibyte.
PIXEL_COPY_CHUNKSIZE = 1024 ** 2


def check_offset(filelen, offset, length):
    """
    Check if a specific number of bytes can be read from a file at a given
    offset.

    :param filelen: the length of the file.
    :param offset: an absolute offset in the file.
    :param length: the number of bytes to read.
    :return: True if the offset and length are possible, false if not.
    """
    # The minimum offset is the length of the tiff header
    allowed = offset >= 8 and length >= 0 and offset + length <= filelen
    if not allowed:
        logger.warning(
            'Cannot read %d (0x%x) bytes from desired offset %d (0x%x).',
            length, length, offset, offset)
    return allowed


def read_tiff(path, maxUnknown=None, strict=False):
    """
    Read the non-imaging data from a TIFF and return a Python structure with
    the results.  The path may optionally be terminated with
    [,<IFD #>[,[<SubIFD tag name or number>:]<SubIFD #>[,<IFD #>...]]
    If a component is not specified, all of the IFDs from that level are used,
    e.g., ",1" will read IFD 1 and all subifds, ",1,0" or ",1:SubIFD:0" will
    read the chain of IFDs in the first SubIFD record, ",1,0,2" will read IFD 2
    from IFD 1's first SubIFD.

    The output is an "info" dictionary containing the following keys:
    - ifds: a list of ifd records
    - path_or_fobj: the path of the file or a file-like object referencing the
        tiff file.
    - size: the total length of the tiff file in bytes.
    - header: the first four bytes of the tiff file
    - bigEndian: True if big endian, False if little endian
    - bigtiff: True if bigtiff, False if classic
    - endianPack: the byte-ordering-mark for struct.unpack (either '<' or '>')
    - firstifd: the offset of the first IFD in the file.
    Each IFD is a dictionary containing the following keys:
    - offset: the offset of this ifd.
    - path_or_fobj, size, bigEndian, bigtiff: copied from the file's info
        dictionary.
    - tagcount: number of tags in the IFD
    - tags: a dictionary of tags in this IFD.  The keys are the integer tag
        values.
    Each IFD tag is a dictionary containing the following keys:
    - datatype: the Datatype of the tag
    - count: the number of elements in the tag.  For most numeric values, this
        is the total number of entries.  For RATIONAL and SRATIONAL, this is
        the number of pairs of entries.  For ASCII, this is the length in bytes
        including a terminating null.  For UNDEFINED, this is the length in
        bytes.
    - datapos: the offset within the file (always within the IFD) that the data
        or offset to the data is located.
    - [offset]: if the count is large enough that the data cannot be stored in
        the IFD, this is the offset within the file of the data associated with
        the tag.
    - [ifds]: if the tag contains sub-ifds, this is a list of lists of IFDs.

    :param path: the file or stream to read.
    :param maxUnknown: if not None, stop reading after this many unknown
        datatypes.
    :param strict: if True, detect cyclic directory references instead of
        looping on them, and record directories that could not be read
        completely (for instance, because they are truncated, cyclic, or
        contain an unknown datatype) in an 'incomplete' key of the returned
        info dictionary.  If False, the read behaves as it always has.
    :returns: a dictionary of information on the tiff file.
    """
    limitIFDs = None
    info = {
        'ifds': [],
    }
    if maxUnknown is not None and maxUnknown >= 0:
        info['maxUnknown'] = maxUnknown
    if not is_filelike_object(path):
        for splits in range(1, len(str(path).split(','))):
            parts = str(path).rsplit(',', splits)
            if os.path.exists(parts[0]):
                limitIFDs = parts[1:]
                path = parts[0]
                break
    with OpenPathOrFobj(path, 'rb') as tiff:
        info['path_or_fobj'] = tiff if is_filelike_object(path) else path
        tiff.seek(0, os.SEEK_END)
        info['size'] = tiff.tell()
        tiff.seek(0)
        header = tiff.read(4)
        info['header'] = header
        if header not in (b'II\x2a\x00', b'MM\x00\x2a', b'II\x2b\x00', b'MM\x00\x2b'):
            raise TifftoolsError('Not a known tiff header for %s' % path)
        info['bigEndian'] = header[:2] == b'MM'
        info['endianPack'] = bom = '>' if info['bigEndian'] else '<'
        info['bigtiff'] = b'\x2b' in header[2:4]
        if info['bigtiff']:
            offsetsize, zero, nextifd = struct.unpack(bom + 'HHQ', tiff.read(12))
            if offsetsize != 8 or zero != 0:
                msg = 'Unexpected offset size'
                raise TifftoolsError(msg)
        else:
            nextifd = struct.unpack(bom + 'L', tiff.read(4))[0]
        info['firstifd'] = nextifd
        activeIfds = set() if strict else None
        chainIfds = set() if strict else None
        while nextifd:
            if chainIfds is not None:
                if nextifd in chainIfds:
                    logger.warning(
                        'Cyclic IFD chain at offset %d (0x%x)', nextifd, nextifd)
                    info.setdefault(
                        'incomplete',
                        'cyclic directory reference at offset %d (0x%x)' % (nextifd, nextifd))
                    break
                chainIfds.add(nextifd)
            nextifd = read_ifd(tiff, info, nextifd, info['ifds'], activeIfds=activeIfds)
    logger.debug('read_tiff: %s', info)
    if limitIFDs:
        info, _ = read_tiff_limit_ifds(info, limitIFDs)
    return info


def read_tiff_limit_ifds(info, limitRecords, tagSet=Tag):
    """
    Based on a list of ifd limits, reduce the ifds returned.  The list
    alternates between <IFD #> and [tag number or name:]<SubIFD #>.

    :param info: tiff file information dictionary.
    :param limitRecords: a list of limit records.
    :param tagSet: the TiffConstantSet class to use for tags.
    :returns: tiff file information dictionary with reduced IFDs.
    :returns: tagSet: the tag set used in the last IFD.
    """
    if not limitRecords or not len(limitRecords):
        return info, tagSet
    ifd = info['ifds'][int(limitRecords[0])]
    if len(limitRecords) > 1:
        tagName, subIFDNum = 'SubIFD', limitRecords[1]
        if ':' in limitRecords[1]:
            tagName, subIFDNum = limitRecords[1].split(':', 1)
        tag = get_or_create_tag(tagName, tagSet)
        tagSet = tag.get('tagset')
        ifds = ifd['tags'][int(tag)]['ifds'][int(subIFDNum)]
    else:
        ifds = [ifd]
    info = info.copy()
    info['ifds'] = ifds
    info, tagSet = read_tiff_limit_ifds(info, limitRecords[2:], tagSet)
    info['ifdReduction'] = limitRecords
    return info, tagSet


def read_ifd(tiff, info, ifdOffset, ifdList, tagSet=Tag, activeIfds=None):
    """
    Read an IFD and any subIFDs.

    :param tiff: the open tiff file object.
    :param info: the total result structure.  Used to track offset locations
        and contains big endian and bigtiff flags.
    :param ifdOffset: byte location in file of this ifd.
    :param ifdList: a list that this ifd will be appended to.
    :param tagSet: the TiffConstantSet class to use for tags.
    :param activeIfds: if not None, a set of ifd offsets that are currently
        being read; it is used to detect cyclic references.  When specified,
        directories that cannot be read completely are recorded in an
        'incomplete' key of the info dictionary.
    """
    logger.debug(f'read_ifd: {ifdOffset} (0x{ifdOffset:X})')
    bom = info['endianPack']
    if not check_offset(info['size'], ifdOffset, 16 if info['bigtiff'] else 6):
        if activeIfds is not None:
            info.setdefault(
                'incomplete',
                'cannot read directory at offset %d (0x%x)' % (ifdOffset, ifdOffset))
        return None
    if activeIfds is not None:
        if ifdOffset in activeIfds:
            logger.warning('Cyclic IFD reference at offset %d (0x%x)', ifdOffset, ifdOffset)
            info.setdefault(
                'incomplete',
                'cyclic directory reference at offset %d (0x%x)' % (ifdOffset, ifdOffset))
            return None
        activeIfds.add(ifdOffset)
    try:
        ifd = {
            'offset': ifdOffset,
            'tags': {},
            'path_or_fobj': info['path_or_fobj'],
            'size': info['size'],
            'bigEndian': info['bigEndian'],
            'bigtiff': info['bigtiff'],
            # Record the byte order of the source file separately, so that
            # pixel data can still be interpreted correctly even if the ifd
            # record's bigEndian flag is changed to select the output order.
            'sourceBigEndian': info['bigEndian'],
        }
        tiff.seek(ifdOffset)
        if info['bigtiff']:
            ifd['tagcount'] = struct.unpack(bom + 'Q', tiff.read(8))[0]
        else:
            ifd['tagcount'] = struct.unpack(bom + 'H', tiff.read(2))[0]
        for _entry in range(ifd['tagcount']):
            if info['bigtiff']:
                tag, datatype, count, data = struct.unpack(bom + 'HHQQ', tiff.read(20))
                datalen = 8
            else:
                tag, datatype, count, data = struct.unpack(bom + 'HHLL', tiff.read(12))
                datalen = 4
            taginfo = {
                'datatype': datatype,
                'count': count,
                'datapos': tiff.tell() - datalen,
            }
            if datatype not in Datatype:
                if 'maxUnknown' in info:
                    info.setdefault('unknownDatatype', 0)
                    info['unknownDatatype'] += 1
                    if info['unknownDatatype'] + info.get('unknownTag', 0) > info['maxUnknown']:
                        logger.info('Exceeded maximum unknown limit')
                        return None
                logger.warning(
                    'Unknown datatype %d (0x%X) in tag %d (0x%X)', datatype, datatype, tag, tag)
                continue
            if count * Datatype[taginfo['datatype']].size > datalen:
                if (tagSet and tag in tagSet and tagSet[tag].get('ndpi_offset') and (
                        not info.get('size') or info['size'] >= 0x100000000)):
                    info['ndpi'] = True
                    data = ifdOffset - (
                        (ifdOffset - data) & 0xFFFFFFFF) if data < ifdOffset else data
                taginfo['offset'] = data
            if tag in ifd['tags']:
                logger.warning('Duplicate tag %d: data at %d and %d' % (
                    tag, ifd['tags'][tag]['datapos'], taginfo['datapos']))
            ifd['tags'][tag] = taginfo
        if info['bigtiff'] or info.get('ndpi'):
            nextifd = struct.unpack(bom + 'Q', tiff.read(8))[0]
        else:
            nextifd = struct.unpack(bom + 'L', tiff.read(4))[0]
        read_ifd_tag_data(tiff, info, ifd, tagSet, activeIfds=activeIfds)
        ifdList.append(ifd)
        return nextifd
    finally:
        if activeIfds is not None:
            activeIfds.discard(ifdOffset)


@functools.lru_cache(maxsize=10)
def memoize_rawdata(rawdata):
    """
    Deduplicate large chunks of repeated rawdata.

    If data is repeated, this will return a reference to the first instance,
    which will avoid allocating memory for each repetition.

    :param rawdata: an object to possibly deduplicate
    :returns: an equivalent object
    """
    return rawdata


def read_ifd_tag_data(tiff, info, ifd, tagSet=Tag, activeIfds=None):
    """
    Read data from tags; read subifds.

    :param tiff: the open tiff file object.
    :param info: the total result structure.  Used to track offset locations
        and contains big endian and bigtiff flags.
    :param ifd: the ifd record to get data for.
    :param tagSet: the TiffConstantSet class to use for tags.
    :param activeIfds: if not None, a set of ifd offsets that are currently
        being read; it is used to detect cyclic references.  When specified,
        directories that cannot be read completely are recorded in an
        'incomplete' key of the info dictionary.
    """
    bom = info['endianPack']
    for tag, taginfo in ifd['tags'].items():
        tag = get_or_create_tag(tag, tagSet)
        typesize = Datatype[taginfo['datatype']].size
        pos = taginfo.get('offset', taginfo['datapos'])
        if not check_offset(info['size'], pos, taginfo['count'] * typesize):
            if activeIfds is not None:
                info.setdefault(
                    'incomplete',
                    'cannot read data for tag %d (0x%x) in directory at offset '
                    '%d (0x%x)' % (int(tag), int(tag), ifd['offset'], ifd['offset']))
            return
        tiff.seek(pos)
        rawdata = tiff.read(taginfo['count'] * typesize)
        if Datatype[taginfo['datatype']].pack:
            taginfo['data'] = list(struct.unpack(
                bom + Datatype[taginfo['datatype']].pack * taginfo['count'], rawdata))
        elif Datatype[taginfo['datatype']] == Datatype.ASCII:
            try:
                taginfo['data'] = rawdata.rstrip(b'\x00').decode()
            except UnicodeDecodeError:
                taginfo['data'] = rawdata
            # TODO: Handle null-separated lists
        else:
            if len(rawdata) > 100000:
                taginfo['data'] = memoize_rawdata(rawdata)
            else:
                taginfo['data'] = rawdata
        if ((hasattr(tag, 'isIFD') and tag.isIFD()) or
                Datatype[taginfo['datatype']] in (Datatype.IFD, Datatype.IFD8)):
            taginfo['ifds'] = []
            subifdOffsets = taginfo['data']
            for subidx, subifdOffset in enumerate(subifdOffsets):
                subifdRecord = []
                taginfo['ifds'].append(subifdRecord)
                nextifd = subifdOffset
                chainIfds = set() if activeIfds is not None else None
                while nextifd:
                    if chainIfds is not None:
                        if nextifd in chainIfds:
                            logger.warning(
                                'Cyclic IFD chain at offset %d (0x%x)', nextifd, nextifd)
                            info.setdefault(
                                'incomplete',
                                'cyclic directory reference at offset %d (0x%x)' % (
                                    nextifd, nextifd))
                            break
                        chainIfds.add(nextifd)
                    nextifd = read_ifd(
                        tiff, info, nextifd, subifdRecord, getattr(tag, 'tagset', None),
                        activeIfds=activeIfds)
                    if subidx + 1 < len(subifdOffsets) and nextifd == subifdOffsets[subidx + 1]:
                        logger.warning('SubIFDs are double referenced')
                        break


class _SwapBlock():
    """
    A pixel data block that must be byte-swapped when copied.

    :param source: identity of the source tiff.
    :param offset: offset of the block within the source tiff.
    :param length: number of bytes in the block.
    :param sampleWidth: width of each sample in bytes; only two-byte samples
        are actually swapped.
    """

    def __init__(self, source, offset, length, sampleWidth):
        self.source = source
        self.offset = offset
        self.length = length
        self.sampleWidth = sampleWidth


def _source_identity(path_or_fobj):
    """
    Get a stable identity for a source tiff referenced by an ifd.  File paths
    are normalized to absolute paths.  File-like objects use their object id.

    :param path_or_fobj: the ifd's path_or_fobj value.
    :returns: a hashable source identity.
    """
    if is_filelike_object(path_or_fobj):
        return ('fobj', id(path_or_fobj))
    return ('path', os.path.abspath(str(path_or_fobj)))


def _source_identity_from_open(src):
    """
    Get the source identity from an open source file object.

    :param src: an open binary file object, as used in write_tag_data.
    :returns: a hashable source identity matching _source_identity.
    """
    name = getattr(src, 'name', None)
    if isinstance(name, (str, os.PathLike)):
        return ('path', os.path.abspath(os.fspath(name)))
    return ('fobj', id(src))


def _ifd_source_big_endian(ifd):
    """
    Get the byte order of the file an ifd was read from.  The sourceBigEndian
    value is recorded by read_ifd; ifd records built by other means fall back
    to the ifd's own bigEndian flag.

    :param ifd: an ifd record.
    :returns: True for big-endian source bytes, False for little-endian.
    """
    return bool(ifd.get('sourceBigEndian', ifd.get('bigEndian', False)))


def _iter_write_ifds(ifds):
    """
    Iterate over every ifd in a write list, including ifds stored in subifd
    tags.

    :param ifds: a list of ifd records.
    :yields: each ifd record, parents before their subdirectories.
    """
    for ifd in ifds:
        yield ifd
        for taginfo in ifd.get('tags', {}).values():
            for subifdList in taginfo.get('ifds') or []:
                yield from _iter_write_ifds(
                    subifdList if isinstance(subifdList, list) else [subifdList])


def _tag_scalar(ifd, tag, default=None):
    """
    Read the single value of a scalar tag, returning a default when the tag is
    absent.

    :param ifd: an ifd record.
    :param tag: the tag to read.
    :param default: value to return when the tag is absent.
    :returns: the tag's first value, or the default.
    """
    taginfo = ifd['tags'].get(int(tag))
    if taginfo is None or taginfo.get('data') is None:
        return default
    return taginfo['data'][0]


def _pixel_tag_sample_width(ifd):
    """
    Get the width in bytes of a directory's pixel samples from its
    BitsPerSample tag.  All samples are assumed to share a width, as enforced
    for directories that need byte swapping.  A missing BitsPerSample tag
    means the default one-bit-per-sample images, which use one-byte blocks.

    :param ifd: an ifd record with strip or tile tags.
    :returns: the sample width in bytes, at least 1.
    """
    bitsTag = ifd['tags'].get(int(Tag.BitsPerSample))
    if bitsTag is None or not bitsTag.get('data'):
        return 1
    return max(1, bitsTag['data'][0] // 8)


def _pixel_swap_sample_width(ifd):
    """
    Validate a pixel directory whose bytes need reordering for the output
    byte order and return the sample width in bytes.

    Only uncompressed (Compression=1), un-predicted (Predictor=1),
    msb-first-byte (FillOrder=1) directories of unsigned samples
    (SampleFormat=1 or absent) whose BitsPerSample are all 8 or all 16 are
    accepted.  Predictor, FillOrder, and SampleFormat default to 1 when
    absent.

    :param ifd: an ifd record that needs byte-order conversion.
    :returns: the sample width in bytes (8 or 16 bits -> 1 or 2 bytes).
    :raises TifftoolsError: if the directory cannot be byte-swapped.
    """
    tags = ifd['tags']
    compression = _tag_scalar(ifd, Tag.Compression, 1)
    if compression != 1:
        msg = (
            'Cannot change byte order of directory at offset %d (0x%x): '
            'only uncompressed image data (Compression=1) is supported, got '
            'Compression=%s.' % (ifd.get('offset', 0), ifd.get('offset', 0), compression))
        raise TifftoolsError(msg)
    predictor = _tag_scalar(ifd, Tag.Predictor, 1)
    if predictor != 1:
        msg = (
            'Cannot change byte order of directory at offset %d (0x%x): only '
            'image data without a predictor (Predictor=1) is supported, got '
            'Predictor=%s.' % (ifd.get('offset', 0), ifd.get('offset', 0), predictor))
        raise TifftoolsError(msg)
    fillorder = _tag_scalar(ifd, Tag.FillOrder, 1)
    if fillorder != 1:
        msg = (
            'Cannot change byte order of directory at offset %d (0x%x): only '
            'FillOrder=1 image data is supported, got FillOrder=%s.' % (
                ifd.get('offset', 0), ifd.get('offset', 0), fillorder))
        raise TifftoolsError(msg)
    formatTag = tags.get(int(Tag.SampleFormat))
    sampleformats = formatTag['data'] if formatTag is not None else [1]
    if any(sampleformat != 1 for sampleformat in sampleformats):
        msg = (
            'Cannot change byte order of directory at offset %d (0x%x): only '
            'unsigned samples (SampleFormat=1) are supported, got '
            'SampleFormat=%s.' % (ifd.get('offset', 0), ifd.get('offset', 0), sampleformats))
        raise TifftoolsError(msg)
    bitsTag = tags.get(int(Tag.BitsPerSample))
    bits = bitsTag['data'] if bitsTag is not None else [1]
    if not bits or any(bitsPerSample not in (8, 16) for bitsPerSample in bits) or \
            len(set(bits)) != 1:
        msg = (
            'Cannot change byte order of directory at offset %d (0x%x): all '
            'samples must use either 8 or 16 BitsPerSample, got %s.' % (
                ifd.get('offset', 0), ifd.get('offset', 0), bits))
        raise TifftoolsError(msg)
    return bits[0] // 8


def _plan_pixel_endian_swap(ifds, destBigEndian):
    """
    Build the plan for byte-swapping pixel data when writing the ifds with a
    different byte order than their sources.

    Directories whose source byte order matches the output are skipped, as are
    directories containing only 8-bit samples (their bytes are order
    independent).  Every directory that needs conversion is validated first;
    a TifftoolsError is raised before any output is written.  Strip and tile
    blocks are covered, including blocks in subdirectories.

    :param ifds: the list of ifd records to write.
    :param destBigEndian: the output byte order, True for big-endian.
    :returns: a dictionary keyed by (source identity, source offset, sample
        width) with the _SwapBlock for every block that needs swapping.
    :raises TifftoolsError: if a directory needing conversion is not supported.
    """
    swapLookup = {}
    for ifd in _iter_write_ifds(ifds):
        if _ifd_source_big_endian(ifd) == bool(destBigEndian):
            continue
        sampleWidth = _pixel_swap_sample_width(ifd)
        if sampleWidth == 1:
            # Eight-bit samples are represented by a single byte, so their
            # bytes do not depend on the file's byte order.
            continue
        source = _source_identity(ifd.get('path_or_fobj', False))
        for offsetTag, countTag in (
                (Tag.StripOffsets, Tag.StripByteCounts),
                (Tag.TileOffsets, Tag.TileByteCounts)):
            offsetInfo = ifd['tags'].get(int(offsetTag))
            if offsetInfo is None:
                continue
            countInfo = ifd['tags'].get(int(countTag))
            if countInfo is None or countInfo.get('data') is None or \
                    len(offsetInfo['data']) != len(countInfo['data']):
                msg = (
                    'Offsets and byte counts do not correspond in directory '
                    'at offset %d (0x%x).' % (ifd.get('offset', 0), ifd.get('offset', 0)))
                raise TifftoolsError(msg)
            for offset, length in zip(offsetInfo['data'], countInfo['data']):
                if not offset or length == 0:
                    continue
                if length < 0 or not check_offset(ifd.get('size', 0), offset, length):
                    msg = (
                        'Byte range at offset %d (0x%x) with length %d in '
                        'directory at offset %d (0x%x) is out of bounds.' % (
                            offset, offset, length, ifd.get('offset', 0), ifd.get('offset', 0)))
                    raise TifftoolsError(msg)
                if length % 2:
                    msg = (
                        'Cannot change byte order of directory at offset %d '
                        '(0x%x): 16-bit pixel block at offset %d (0x%x) has an '
                        'odd byte length %d.' % (
                            ifd.get('offset', 0), ifd.get('offset', 0),
                            offset, offset, length))
                    raise TifftoolsError(msg)
                swapLookup.setdefault(
                    (source, offset, sampleWidth),
                    _SwapBlock(source, offset, length, sampleWidth))
    return swapLookup


def _swap_16bit_bytes(data):
    """
    Swap the two bytes of every 16-bit sample in a chunk.  The chunk length
    must be even.

    :param data: an even-length bytes-like chunk.
    :returns: a bytearray with the bytes swapped.
    """
    swapped = bytearray(len(data))
    swapped[0::2] = data[1::2]
    swapped[1::2] = data[0::2]
    return swapped


def _stream_pixel_block(src, dest, length, swapWidth, hasher=None):
    """
    Copy a pixel block from the open source to the destination in chunks no
    larger than one mebibyte, byte-swapping 16-bit samples as needed.  The
    full block is never held in memory at once.

    :param src: the open source file.
    :param dest: the open destination file, or None to only compute a hash.
    :param length: the number of bytes to copy.
    :param swapWidth: 2 to swap 16-bit samples, otherwise copy bytes as-is.
    :param hasher: optional hashlib hasher updated with the output bytes.
    """
    remaining = length
    while remaining:
        chunk = src.read(min(remaining, PIXEL_COPY_CHUNKSIZE))
        if not chunk:
            break
        if swapWidth == 2:
            chunk = _swap_16bit_bytes(chunk)
        if hasher is not None:
            hasher.update(chunk)
        if dest is not None:
            dest.write(chunk)
        remaining -= len(chunk)


def write_tiff(ifds, path, bigEndian=None, bigtiff=None, allowExisting=False,
               ifdsFirst=False, dedup=False, swapLookup=None):
    """
    Write a tiff file based on data in a list of ifds.

    The ifds or info record that is passed only needs a subset of the fields
    that are populated by read_tiff.  Specifically, if either bigEndian or
    bigtiff are None, their value istaken from either the main info dictionary,
    if passed, or the first IFD if not.  Otherwise, only the 'ifds' key is used
    in the info dictionary.  For each IFD, only the 'path_or_fobj' and 'tags'
    keys are used.  For IFD tags, either the 'ifds' or the 'datatype' and
    'data' tags are used.

    When the output byte order differs from a source directory's byte order,
    its strip and tile pixel data is reencoded.  Only uncompressed
    (Compression=1), un-predicted (Predictor=1), FillOrder=1 directories of
    unsigned samples with all 8-bit or all 16-bit BitsPerSample can be
    reordered; other directories raise a TifftoolsError.  Eight-bit sample
    bytes are copied unchanged, while 16-bit samples are byte-swapped so that
    their numeric values are preserved.

    :param ifds: either a list of ifds, a single ifd record, or a read_tiff
        info record.
    :param path: output path or stream.
    :param bigEndian: True for big endian, False for little endian, None for
        use the endian set in the first ifd.
    :param bigtiff: True for bigtiff, False for small tiff, None for use the
        bigtiff value in the first ifd.  If the small tiff is started and the
        file exceeds 4Gb, it is rewritten as bigtiff.  Note that this doesn't
        just convert to bigtiff, but actually rewrites the file to avoid
        unaccounted bytes in the file.
    :param allowExisting: if False, raise an error if the path already exists.
    :param ifdsFirst: if True, write IFDs before their respective data.  When
        this is not set, data is stored (mixed tag and offset data),(ifd),
        (mixed tag and offset data),(ifd),...  When it is set, data is stored
        (ifd),(tag data),(ifd),(tag data),...,(offset data),(offset data),...
        This is not quite the COG specification, as that requires only the
        strip or tile offset data to be at the end, and that data to be ordered
        with the smallest image first, but if there are multiple conceptual
        images, each one in turn (e.g., level0,level1,level2,...,level0,level1,
        level2,...,...).
    :param dedup: if False, all data is written.  If True, data blocks that
        produce identical output bytes are only written once.
    :param swapLookup: an internal mapping of pixel blocks that need byte
        swapping.  When None, the plan is built and validated up front.
    """
    if isinstance(ifds, dict):
        bigEndian = ifds.get('bigEndian') if bigEndian is None else bigEndian
        bigtiff = ifds.get('bigtiff') if bigtiff is None else bigtiff
        ifds = ifds.get('ifds', [ifds])
    bigEndian = ifds[0].get('bigEndian', False) if bigEndian is None else bigEndian
    bigtiff = ifds[0].get('bigtiff', False) if bigtiff is None else bigtiff
    # Validate every directory that needs byte-order conversion and build the
    # block plan before opening the destination, so an unsupported directory
    # never creates or alters the output file.
    if swapLookup is None:
        swapLookup = _plan_pixel_endian_swap(ifds, bigEndian)
    finalpath = path
    if not is_filelike_object(path) and os.path.exists(path):
        if not allowExisting:
            msg = 'File already exists'
            raise TifftoolsError(msg)
        with tempfile.NamedTemporaryFile(
                prefix=os.path.basename(path), dir=os.path.dirname(path)) as temppath:
            path = temppath.name
    try:
        with OpenPathOrFobj(path, 'wb') as dest:
            bom = '>' if bigEndian else '<'
            header = b'II' if not bigEndian else b'MM'
            if bigtiff:
                header += struct.pack(bom + 'HHHQ', 0x2B, 8, 0, 0)
                ifdPtr = len(header) - 8
            else:
                header += struct.pack(bom + 'HL', 0x2A, 0)
                ifdPtr = len(header) - 4
            dest.write(header)
            origifdPtr = ifdPtr
            try:
                for datadest, ifddest in _ifdsPass(ifdsFirst, dest):
                    ifdPtr = origifdPtr
                    if bool(dedup):
                        dedup = {
                            'hashes': {}, 'reused': 0,
                            'hashlog': {} if not isinstance(dedup, dict) else
                            dedup.get('hashlog', {})}
                    for ifd in ifds:
                        ifdPtr = write_ifd(
                            datadest, ifddest, bom, bigtiff, ifd, ifdPtr,
                            ifdsFirst=ifdsFirst, dedup=dedup, swapLookup=swapLookup)
            except MustBeBigTiffError:
                # This can only be raised if bigtiff is false
                dest.seek(0)
                dest.truncate(0)
                write_tiff(ifds, dest, bigEndian, True, ifdsFirst=ifdsFirst,
                           dedup=bool(dedup), swapLookup=swapLookup)
            else:
                if dedup and dedup['reused']:
                    logger.info('Deduplication reused %d block(s)', dedup['reused'])
    except BaseException:
        if path != finalpath:
            os.unlink(path)
        raise
    else:
        if path != finalpath:
            # By copying the tempfile to the existing destination, the target
            # path keeps its inode
            with open(finalpath, 'r+b') as fdest, open(path, 'rb') as fsrc:
                fdest.truncate(0)
                shutil.copyfileobj(fsrc, fdest)
            os.unlink(path)


class _WriteTracker():
    """
    Provide a class that simulates enough of a I/O class to track length and
    offset.
    """

    def __init__(self, pos):
        self.pos = self.len = pos

    def write(self, data):
        self.pos += len(data)
        if self.pos > self.len:
            self.len = self.pos

    def tell(self):
        return self.pos

    def seek(self, offset, whence=os.SEEK_SET):
        self.pos = (self.len if whence == os.SEEK_END else (
            self.pos if whence == os.SEEK_CUR else 0)) + offset


def _ifdsPass(ifdsFirst, dest):
    """
    To handle writing IFDs before or after their associated data, return a
    pair of pointers to handle writing data.  For writing IFDs after the data,
    these are the same.  We write the data, collecting the location of the
    output as we go.  For writing IFDs first, we take three passes.  On the
    first pass, we don't actually write any data, we just collect lengths so
    that we can allocate the appropriate space for the IFD.  For the second
    pass, we write the actual IFD using the correct offsets but don't write the
    data.  Lasttly, we write the actual data.

    :param ifdsFirst: if True, ifds are written before data.
    :param dest: the original destination I/O pointer.
    :yields: the data destination I/O pointer and the ifd destination I/O
        pointer.
    """
    if not ifdsFirst:
        yield dest, dest
    else:
        ifddest = _WriteTracker(0)
        yield _WriteTracker(dest.tell()), ifddest
        yield _WriteTracker(dest.tell() + ifddest.tell()), dest
        yield dest, _WriteTracker(0)


def _adjustTaginfoForNonBigtiff(bigtiff, taginfo):
    """
    If this isn't a bigtiff, check if a datatype is one that isn't supported
    by non-bigtiff and convert it to the smaller size if possible.

    :param bigtiff: True if this is a bigtiff.
    :param taginfo: the tag with the current datatype, possibly modified.
    """
    if not bigtiff and Datatype[taginfo['datatype']] in {
            Datatype.LONG8, Datatype.SLONG8}:
        if Datatype[taginfo['datatype']] == Datatype.LONG8 and all(
                x < 2**32 for x in taginfo['data']):
            taginfo['datatype'] = Datatype.LONG.value
        elif Datatype[taginfo['datatype']] == Datatype.SLONG8 and all(
                abs(x) < 2**31 for x in taginfo['data']):
            taginfo['datatype'] = Datatype.SLONG.value
        else:
            msg = 'There are datatypes that require bigtiff format.'
            raise MustBeBigTiffError(msg)


def _checkDataForNonBigtiff(bigtiff, data):
    """
    If this is not a bigtiff, check that all values in the data array can fit
    in a uint32 value.

    :param bigtiff: True if this is a bigtiff.
    :param data: an array of integers to check.
    """
    if not bigtiff and any(val for val in data if val >= 0x100000000):
        msg = 'The file is large enough it must be in bigtiff format.'
        raise MustBeBigTiffError(msg)


def _writeDeferredData(bigtiff, bom, dest, ifd, ifdrecord, deferredData):
    """
    We can write data from pairs of tags with bytecounts and offsets after we
    have written the offsets and bytecounts themselves.  This is tracked in the
    deferredData dictionary per tag.  The offsets tag entry contains
    information on how to write the data.  The bytecounts tag entry will hold
    the generated byte counts.  The dictionary contains information about where
    this tag data is written in the destination file or the ifdrecord; these
    are updated as needed.

    :param bigtiff: True if this is a bigtiff.
    :param bom: either '<' or '>' for using struct to encode values based on
        endian.
    :param dest: the open file handle to write.
    :param ifd: The ifd record.  This requires the tags dictionary and the
        path value.
    :param ifdrecord: the generated ifdrecord; this is returned, possibly in a
        modified version.
    :param deferredData: a dictionary of tags that need to be written at the
        new dest current location.
    :returns: the modified ifdrecord.
    """
    for ddata in deferredData.values():
        if 'write' in ddata:
            ddata['data'] = write_tag_data(*ddata['write'])
    for ddata in deferredData.values():
        tag = ddata['tag']
        taginfo = ddata.get('taginfo', ifd['tags'][int(tag)])
        data = ddata['data']
        _checkDataForNonBigtiff(bigtiff, data)
        pack = Datatype[taginfo['datatype']].pack
        count = len(data) // len(pack)
        data = struct.pack(bom + pack * count, *data)
        if 'ifdoffset' in ddata:
            ifdrecord = ifdrecord[:ddata['ifdoffset']] + data + \
                ifdrecord[ddata['ifdoffset'] + len(data):]
        else:
            opos = dest.tell()
            dest.seek(ddata['offset'])
            dest.write(data)
            dest.seek(opos)
    return ifdrecord


def write_ifd(datadest, ifddest, bom, bigtiff, ifd, ifdPtr, tagSet=Tag,  # noqa
              ifdsFirst=False, dedup=False, swapLookup=None):
    """
    Write an IFD to a TIFF file.  This copies image data from other tiff files.

    :param datadest: the open file handle to write offset data.
    :param ifddest: the open file handle to write ids and tag data.
    :param bom: either '<' or '>' for using struct to encode values based on
        endian.
    :param bigtiff: True if this is a bigtiff.
    :param ifd: The ifd record.  This requires the tags dictionary and the
        path value.
    :param ifdPtr: a location to write the value of this ifd's start.
    :param tagSet: the TiffConstantSet class to use for tags.
    :param ifdsFirst: if True, write IFDs before their respective data.
        Otherwise, IFDs are written after their data.  IFDs are always adjacent
        to their data.
    :param dedup: if False, all data is written.  Otherwise, a dictionary with
        'hashes' and 'reused', where 'hashes' is a dictionary with keys of
        hashed data that have been written and values of the offsets where it
        was written, and 'reused' is a count of data blocks that were
        deduplicated.
    :param swapLookup: a mapping of (source identity, source offset, sample
        width) to _SwapBlock records for pixel blocks that need byte-order
        conversion.
    :return: the ifdPtr for the next ifd that could be written.
    """
    if swapLookup is None:
        swapLookup = {}
    ptrpack = 'Q' if bigtiff else 'L'
    tagdatalen = 8 if bigtiff else 4
    nextifdPtr = None
    ifdrecord = struct.pack(bom + ('Q' if bigtiff else 'H'), len(ifd['tags']))
    subifdPtrs = {}
    deferredData = {}
    ifdpos = ifddest.tell()
    if ifdsFirst:
        ifdlen = (
            len(ifdrecord) + (20 if bigtiff else 12) * len(ifd['tags']) + (8 if bigtiff else 4))
        ifddest.write(b'\x00' * ifdlen)
    with OpenPathOrFobj(ifd.get('path_or_fobj', False), 'rb') as src:
        for tag, taginfo in sorted(ifd['tags'].items()):
            tag = get_or_create_tag(
                tag, tagSet, **({'datatype': Datatype[taginfo['datatype']]}
                                if taginfo.get('datatype') else {}))
            if tag.isIFD() or taginfo.get('datatype') in (Datatype.IFD, Datatype.IFD8):
                data = [0] * len(taginfo['ifds'])
                taginfo = taginfo.copy()
                taginfo['datatype'] = Datatype.IFD8 if bigtiff else Datatype.IFD
            else:
                data = taginfo['data']
            count = len(data)
            if tag.isOffsetData():
                taginfo = taginfo.copy()
                taginfo['datatype'] = Datatype.LONG8 if bigtiff else Datatype.LONG
                # Pixel strip/tile blocks can carry a byte-swap plan; other
                # offset data (e.g. JPEG tables) is always copied verbatim.
                pixelTag = int(tag) in (int(Tag.StripOffsets), int(Tag.TileOffsets))
                tagSampleWidth = _pixel_tag_sample_width(ifd) if pixelTag else 1
                if isinstance(tag.bytecounts, str):
                    if ifdsFirst:
                        deferredData[int(tagSet[tag.bytecounts])] = {
                            'tag': tagSet[tag.bytecounts],
                            'data': ifd['tags'][int(tagSet[tag.bytecounts])]['data'][:],
                        }
                        deferredData[int(tag)] = {
                            'tag': tag,
                            'data': data[:],
                            'write': (
                                datadest, src, data,
                                deferredData[int(tagSet[tag.bytecounts])]['data'],
                                ifd['size'], dedup, False, swapLookup, tagSampleWidth),
                            'taginfo': taginfo,
                        }
                    else:
                        data = write_tag_data(
                            ifddest, src, data,
                            ifd['tags'][int(tagSet[tag.bytecounts])]['data'],
                            ifd['size'], dedup, swapLookup=swapLookup,
                            sampleWidth=tagSampleWidth)
                else:
                    data = write_tag_data(
                        ifddest, src, data, [tag.bytecounts] * count,
                        ifd['size'], dedup, swapLookup=swapLookup,
                        sampleWidth=tagSampleWidth)
                _checkDataForNonBigtiff(bigtiff, data)
            _adjustTaginfoForNonBigtiff(bigtiff, taginfo)
            if Datatype[taginfo['datatype']].pack:
                pack = Datatype[taginfo['datatype']].pack
                count //= len(pack)
                data = struct.pack(bom + pack * count, *data)
            elif Datatype[taginfo['datatype']] == Datatype.ASCII:
                # Handle null-seperated lists
                data = (data if isinstance(data, bytes) else data.encode()) + b'\x00'
                count = len(data)
            else:
                data = taginfo['data']
            tagrecord = struct.pack(bom + 'HH' + ptrpack, tag, taginfo['datatype'], count)
            if len(data) <= tagdatalen:
                if tag.isIFD() or taginfo.get('datatype') in (Datatype.IFD, Datatype.IFD8):
                    subifdPtrs[tag] = -(len(ifdrecord) + len(tagrecord))
                if int(tag) in deferredData:
                    deferredData[int(tag)]['ifdoffset'] = len(ifdrecord) + len(tagrecord)
                tagrecord += data + b'\x00' * (tagdatalen - len(data))
            else:
                # word alignment for tag position
                if ifddest.tell() % 2:
                    ifddest.write(b'\x00')
                h = None
                tpos = ifddest.tell()
                if tag.isIFD() or taginfo.get('datatype') in (Datatype.IFD, Datatype.IFD8):
                    subifdPtrs[tag] = tpos
                elif dedup:
                    hashkey = hash(data)
                    if hashkey in dedup['hashlog']:
                        h = dedup['hashlog'][hashkey]
                    else:
                        h = hashlib.new(_DEDUP_HASH_METHOD, data).digest()
                        dedup['hashlog'][hashkey] = h
                    if h in dedup['hashes']:
                        tpos = dedup['hashes'][h]
                    else:
                        dedup['hashes'][h] = tpos
                        h = None
                _checkDataForNonBigtiff(bigtiff, [tpos])
                tagrecord += struct.pack(bom + ptrpack, tpos)
                if int(tag) in deferredData:
                    deferredData[int(tag)]['offset'] = tpos
                if not dedup or h is None:
                    ifddest.write(data)
            ifdrecord += tagrecord
        ifdrecord = _writeDeferredData(bigtiff, bom, ifddest, ifd, ifdrecord, deferredData)
    _checkDataForNonBigtiff(bigtiff, [ifddest.tell(), datadest.tell()])
    pos = ifddest.tell()
    # ifds are expected to be on word boundaries
    if pos % 2:
        ifddest.write(b'\x00')
        pos = ifddest.tell()
    ifddest.seek(ifdPtr)
    ifddest.write(struct.pack(bom + ptrpack, ifdpos if ifdsFirst else pos))
    ifddest.seek(ifdpos if ifdsFirst else 0, os.SEEK_SET if ifdsFirst else os.SEEK_END)
    ifddest.write(ifdrecord)
    nextifdPtr = ifddest.tell()
    ifddest.write(struct.pack(bom + ptrpack, 0))
    ifddest.seek(0, os.SEEK_END)
    write_sub_ifds(datadest, ifddest, bom, bigtiff, ifd,
                   ifdpos if ifdsFirst else pos, subifdPtrs,
                   ifdsFirst=ifdsFirst, dedup=dedup, swapLookup=swapLookup)
    return nextifdPtr


def write_sub_ifds(datadest, ifddest, bom, bigtiff, ifd, parentPos, subifdPtrs,
                   tagSet=Tag, ifdsFirst=False, dedup=False, swapLookup=None):
    """
    Write any number of SubIFDs to a TIFF file.  These can be based on tags
    other than the SubIFD tag.

    :param datadest: the open file handle to write offset data.
    :param ifddest: the open file handle to write ifd and tag data.
    :param bom: eithter '<' or '>' for using struct to encode values based on
        endian.
    :param bigtiff: True if this is a bigtiff.
    :param ifd: The ifd record.  This requires the tags dictionary and the
        path value.
    :param parentPos: the location of the parent IFD used for relative storage
        locations.
    :param: subifdPtrs: a dictionary with tags as the keys and value with
        either (a) the absolute location to store the location of the first
        subifd, or (b) a negative number whose absolute value is added to
        parentPos to get the absolute location to store the location of the
        first subifd.
    :param ifdsFirst: if True, write IFDs before their respective data.
        Otherwise, IFDs are written after their data.  IFDs are always adjacent
        to their data.
    :param dedup: if False, all data is written.  Otherwise, a dictionary with
        'hashes' and 'reused', where 'hashes' is a dictionary with keys of
        hashed data that have been written and values of the offsets where it
        was written, and 'reused' is a count of data blocks that were
        deduplicated.
    :param swapLookup: a mapping of pixel blocks that need byte swapping.
    """
    if swapLookup is None:
        swapLookup = {}
    tagdatalen = 8 if bigtiff else 4
    for tag, subifdPtr in subifdPtrs.items():
        if subifdPtr < 0:
            subifdPtr = parentPos + (-subifdPtr)
        for subifd in ifd['tags'][int(tag)]['ifds']:
            if not isinstance(subifd, list):
                subifd = [subifd]
            nextSubifdPtr = subifdPtr
            for ifdInSubifd in subifd:
                nextSubifdPtr = write_ifd(
                    datadest, ifddest, bom, bigtiff, ifdInSubifd,
                    nextSubifdPtr, getattr(tag, 'tagset', None),
                    ifdsFirst=ifdsFirst, dedup=dedup, swapLookup=swapLookup)
            subifdPtr += tagdatalen


def write_tag_data(dest, src, offsets, lengths, srclen, dedup=False,
                   computeOnly=False, swapLookup=None, sampleWidth=1):
    """
    Copy data from a source tiff to a destination tiff, return a list of
    offsets where data was written.

    Pixel blocks listed in swapLookup are byte-swapped as they are copied so
    that their sample values are preserved under the output byte order.  The
    swap plan is keyed by source, source offset, and sample width, so the same
    source bytes referenced by directories of different widths are interpreted
    independently.  Deduplication, when enabled, compares the bytes that are
    actually written to the output: blocks whose source bytes are the same but
    whose output bytes differ are never merged.

    :param dest: the destination file, opened to the location to write.  When
        computeOnly is True, this may be a length-tracking object that is not
        actually written to.
    :param src: the source file.
    :param offsets: an array of offsets where data will be copied from.
    :param lengths: an array of lengths to copy from each offset.
    :param srclen: the length of the source file.
    :param dedup: if False, all data is written.  Otherwise, a dictionary with
        'hashes' and 'reused', where 'hashes' is a dictionary with keys of
        hashed output data that have been written and values of the offsets
        where it was written, and 'reused' is a count of data blocks that were
        deduplicated.
    :param computeOnly: if True, only compute the destination offsets, as used
        for the planning pass of ifdsFirst output; no data is written.
    :param swapLookup: a mapping of (source identity, source offset, sample
        width) to _SwapBlock records for blocks that need byte-order
        conversion.
    :param sampleWidth: the width in bytes of the samples in these blocks (1
        or 2).  Two-byte blocks found in swapLookup are byte-swapped.
    :return: the offsets in the destination file corresponding to the data
        copied.
    """
    if swapLookup is None:
        swapLookup = {}
    if len(offsets) != len(lengths):
        msg = 'Offsets and byte counts do not correspond.'
        raise TifftoolsError(msg)
    source = _source_identity_from_open(src)
    destOffsets = [0] * len(offsets)
    # We preserve the order of the chunks from the original file
    offsetList = sorted([(offset, idx) for idx, offset in enumerate(offsets)])
    olidx = 0
    lastOffset = lastLength = lastOffsetIdx = None
    # Each block records (source offset, length, sample width in bytes).  Blocks
    # are kept distinct when their output bytes would differ.
    blocks = []
    desttell = dest.tell()
    while olidx < len(offsetList):
        offset, idx = offsetList[olidx]
        length = lengths[idx]
        if offset and check_offset(srclen, offset, length):
            # if a block repeats a previous block, continue the pattern
            if lastOffset == offset and lastLength == length:
                destOffsets[idx] = destOffsets[lastOffsetIdx]
                olidx += 1
                continue
            lastOffset, lastLength, lastOffsetIdx = offset, length, idx
            # A block is swapped only when this directory's sample width has a
            # matching swap plan entry for this exact source offset.
            blockWidth = sampleWidth if (source, offset, sampleWidth) in swapLookup else 1
            destOffsets[idx] = desttell
            writeLength = length
            if dedup:
                hashkey = (source, offset, blockWidth)
                if hashkey in dedup['hashlog']:
                    h = dedup['hashlog'][hashkey]
                else:
                    hasher = hashlib.new(_DEDUP_HASH_METHOD)
                    src.seek(offset)
                    _stream_pixel_block(
                        src, None, length, blockWidth, hasher=hasher)
                    h = hasher.digest()
                    dedup['hashlog'][hashkey] = h
                if h in dedup['hashes']:
                    destOffsets[idx] = dedup['hashes'][h]
                    dedup['reused'] += 1
                    writeLength = 0
                else:
                    dedup['hashes'][h] = destOffsets[idx]
            # Group adjacent reads with the same sample width when possible;
            # the biggest overhead is in the actual read call
            if writeLength:
                if (len(blocks) and blockWidth == blocks[-1][2] and
                        offset == blocks[-1][0] + blocks[-1][1]):
                    blocks[-1] = (blocks[-1][0], blocks[-1][1] + writeLength, blockWidth)
                else:
                    blocks.append((offset, writeLength, blockWidth))
                desttell += writeLength
        olidx += 1
    if not computeOnly:
        for offset, length, sampleWidth in blocks:
            src.seek(offset)
            _stream_pixel_block(src, dest, length, sampleWidth)
    return destOffsets


# Verdicts of check_export_isolation.
EXPORTABLE = 'exportable'
OVERLAP = 'overlap'
UNVERIFIABLE = 'unverifiable'


def _iter_ifd_tree(ifds):
    """
    Iterate through a list of ifds, recursively yielding every sub-ifd.

    :param ifds: a list of ifd records.
    :yields: each ifd record in the tree, parents before their sub-ifds.
    """
    for ifd in ifds:
        yield ifd
        for taginfo in ifd['tags'].values():
            for subifd in taginfo.get('ifds') or []:
                yield from _iter_ifd_tree(
                    [subifd] if isinstance(subifd, dict) else subifd)


def _ifd_record_range(info, ifd):
    """
    Get the byte range occupied by an ifd record (the tag count, the tag
    entries, and the next-ifd pointer).

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record.
    :returns: a (start, length) tuple.
    """
    entrylen = 20 if info['bigtiff'] else 12
    size = (8 if info['bigtiff'] else 2) + ifd['tagcount'] * entrylen + (
        8 if info['bigtiff'] else 4)
    return ifd['offset'], size


def _offset_data_pairs(info, ifd, tag, taginfo):
    """
    Get the (offset, length) pairs that a tag with bytecounts refers to.  This
    mirrors the pairing used when copying data blocks by source offset.

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record containing the tag.
    :param tag: the TiffTag of the offset tag.
    :param taginfo: the tag record of the offset tag.
    :returns: a list of (offset, length) pairs.
    :raises TifftoolsError: if the offsets and lengths cannot be paired.
    """
    offsets = taginfo.get('data')
    if offsets is None:
        msg = 'Tag %d (0x%x) in directory at offset %d (0x%x) has no data.' % (
            int(tag), int(tag), ifd['offset'], ifd['offset'])
        raise TifftoolsError(msg)
    if isinstance(tag.bytecounts, str):
        bytecountsTag = ifd['tags'].get(int(Tag[tag.bytecounts]))
        lengths = bytecountsTag.get('data') if bytecountsTag else None
        if lengths is None or len(offsets) != len(lengths):
            msg = 'Offsets and byte counts do not correspond in directory at offset %d (0x%x).' % (
                ifd['offset'], ifd['offset'])
            raise TifftoolsError(msg)
    else:
        lengths = [tag.bytecounts] * len(offsets)
    return list(zip(offsets, lengths))


def _ranges_from_pairs(info, ifd, pairs):
    """
    Convert (offset, length) pairs to half-open byte ranges, checking that
    each range can actually be read from the source.  A zero offset is
    skipped, since no data block is copied for it.

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record the pairs belong to.
    :param pairs: a list of (offset, length) pairs.
    :returns: a list of (start, end, ifd offset) tuples.
    :raises TifftoolsError: if a range is out of bounds.
    """
    ranges = []
    for offset, length in pairs:
        if not offset:
            continue
        if not check_offset(info['size'], offset, length):
            msg = 'Byte range at offset %d (0x%x) with length %d in directory at offset %d (0x%x) is out of bounds.' % (  # noqa
                offset, offset, length, ifd['offset'], ifd['offset'])
            raise TifftoolsError(msg)
        ranges.append((offset, offset + length, ifd['offset']))
    return ranges


def _check_ifd_complete(info, ifd):
    """
    Check that a directory was read completely: its record is within the file
    and every tag has its data.

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record to check.
    :raises TifftoolsError: if the directory was not read completely.
    """
    offset, length = _ifd_record_range(info, ifd)
    if not check_offset(info['size'], offset, length):
        msg = 'Directory record at offset %d (0x%x) extends beyond the end of the file.' % (
            offset, offset)
        raise TifftoolsError(msg)
    for tag, taginfo in ifd['tags'].items():
        if int(taginfo['datatype']) not in Datatype:
            msg = 'Unknown datatype %d (0x%x) in tag %d (0x%x) in directory at offset %d (0x%x).' % (  # noqa
                taginfo['datatype'], taginfo['datatype'], tag, tag, ifd['offset'], ifd['offset'])
            raise TifftoolsError(msg)
        if 'data' not in taginfo and 'ifds' not in taginfo:
            msg = 'Tag %d (0x%x) in directory at offset %d (0x%x) was not read completely.' % (
                tag, tag, ifd['offset'], ifd['offset'])
            raise TifftoolsError(msg)


def _kept_ifd_ranges(info, ifd):
    """
    Collect the source byte ranges that exporting a directory would carry
    over: the directory record itself, tag values stored outside of the
    record, and any data blocks copied by source offset.

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record.
    :returns: a list of (start, end, ifd offset) tuples.
    :raises TifftoolsError: if the ranges cannot be verified.
    """
    _check_ifd_complete(info, ifd)
    offset, length = _ifd_record_range(info, ifd)
    ranges = [(offset, offset + length, ifd['offset'])]
    for tag, taginfo in sorted(ifd['tags'].items()):
        if 'offset' in taginfo:
            pos = taginfo['offset']
            length = taginfo['count'] * Datatype[taginfo['datatype']].size
            if not check_offset(info['size'], pos, length):
                msg = 'Data for tag %d (0x%x) in directory at offset %d (0x%x) is out of bounds.' % (  # noqa
                    tag, tag, ifd['offset'], ifd['offset'])
                raise TifftoolsError(msg)
            ranges.append((pos, pos + length, ifd['offset']))
        if tag in Tag and Tag[tag].isOffsetData():
            ranges += _ranges_from_pairs(
                info, ifd, _offset_data_pairs(info, ifd, Tag[tag], taginfo))
    return ranges


def _excluded_ifd_ranges(info, ifd):
    """
    Collect the protected source byte ranges of an excluded directory: the
    strip and tile pixel bytes.

    :param info: the tiff file information dictionary.
    :param ifd: the ifd record.
    :returns: a list of (start, end, ifd offset) tuples.
    :raises TifftoolsError: if the ranges cannot be verified.
    """
    _check_ifd_complete(info, ifd)
    ranges = []
    for tag in (Tag.StripOffsets, Tag.TileOffsets):
        if int(tag) in ifd['tags']:
            ranges += _ranges_from_pairs(
                info, ifd, _offset_data_pairs(info, ifd, tag, ifd['tags'][int(tag)]))
    return ranges


def _find_overlap(keptRanges, excludedRanges):
    """
    Find an overlap between two lists of (start, end, ifd offset) half-open
    byte ranges.  Ranges of zero length never overlap, and ranges that merely
    touch do not overlap.

    :param keptRanges: ranges used by the retained directories.
    :param excludedRanges: protected ranges of the excluded directories.
    :returns: None if there is no overlap, otherwise a ((start, end), kept ifd
        offset, excluded ifd offset) tuple describing one intersection.
    """
    keptRanges = sorted(r for r in keptRanges if r[0] < r[1])
    excludedRanges = sorted(r for r in excludedRanges if r[0] < r[1])
    kidx = eidx = 0
    while kidx < len(keptRanges) and eidx < len(excludedRanges):
        kstart, kend, kifd = keptRanges[kidx]
        estart, eend, eifd = excludedRanges[eidx]
        if kstart < eend and estart < kend:
            return (max(kstart, estart), min(kend, eend)), kifd, eifd
        if kend < eend:
            kidx += 1
        else:
            eidx += 1
    return None


def _export_isolation_result(excludePages, status, **kwargs):
    """
    Build a check_export_isolation result dictionary, including a formatted
    message.

    :param excludePages: the list of excluded top-level page numbers.
    :param status: one of 'exportable', 'overlap', or 'unverifiable'.
    :param kwargs: additional entries for the result dictionary.
    :returns: the result dictionary.
    """
    result = {'exclude': list(excludePages), 'status': status}
    result.update(kwargs)
    pages = ','.join(str(page) for page in result['exclude'])
    if status == OVERLAP:
        start, end = result['overlapRange']
        detail = 'overlap: kept directory at offset %d (0x%x) and excluded directory at offset %d (0x%x) share byte range [%d, %d)' % (  # noqa
            result['keptIfdOffset'], result['keptIfdOffset'],
            result['excludedIfdOffset'], result['excludedIfdOffset'], start, end)
    elif status == UNVERIFIABLE:
        detail = 'unverifiable: %s' % result['reason']
    else:
        detail = 'exportable'
    result['message'] = 'Excluding page(s) %s: %s' % (pages, detail)
    return result


def check_export_isolation(info, excludePages):
    """
    Check whether a tiff file, as read by read_tiff, can be exported without
    some of its top-level pages while guaranteeing that the remaining pages do
    not reference any pixel bytes of the excluded pages.  Excluding a page
    also excludes its subdirectories.  The strip and tile pixel bytes of every
    excluded directory are protected: if a directory record, a tag value
    stored outside of its record, or any data block copied by source offset of
    a retained directory occupies even one byte of a protected half-open byte
    range, the file cannot be exported.  Ranges that merely touch and ranges
    of zero length do not count as overlapping.

    The info record should come from a strict read (read_tiff with
    maxUnknown=0 and strict=True) so that directories that were not read
    completely are detected.

    :param info: the tiff file information dictionary from read_tiff.
    :param excludePages: an iterable of 0-based top-level page numbers to
        exclude, or a single page number.
    :returns: a dictionary with a 'status' of 'exportable', 'overlap', or
        'unverifiable', a 'message' describing the verdict, and, for
        'overlap', 'keptIfdOffset', 'excludedIfdOffset', and 'overlapRange'
        entries; for 'unverifiable', a 'reason' entry.
    """
    if isinstance(excludePages, int):
        excludePages = [excludePages]
    excludePages = list(excludePages)
    ifds = info.get('ifds') or []
    if info.get('ifdReduction'):
        return _export_isolation_result(
            excludePages, UNVERIFIABLE,
            reason='input is not a complete tiff file')
    if info.get('unknownDatatype'):
        return _export_isolation_result(
            excludePages, UNVERIFIABLE,
            reason='file contains an unknown datatype')
    if info.get('incomplete'):
        return _export_isolation_result(
            excludePages, UNVERIFIABLE,
            reason='file was not read completely: %s' % info['incomplete'])
    invalid = [page for page in excludePages
               if not isinstance(page, int) or page < 0 or page >= len(ifds)]
    if invalid:
        return _export_isolation_result(
            excludePages, UNVERIFIABLE,
            reason='invalid page number(s): %s' % ', '.join(str(page) for page in invalid))
    excluded = set(excludePages)
    keptIdx = [idx for idx in range(len(ifds)) if idx not in excluded]
    if not keptIdx:
        return _export_isolation_result(
            excludePages, UNVERIFIABLE, reason='no pages remain after exclusion')
    try:
        excludedRanges = []
        for ifd in _iter_ifd_tree([ifd for idx, ifd in enumerate(ifds) if idx in excluded]):
            excludedRanges += _excluded_ifd_ranges(info, ifd)
        keptRanges = []
        for ifd in _iter_ifd_tree([ifd for idx, ifd in enumerate(ifds) if idx not in excluded]):
            keptRanges += _kept_ifd_ranges(info, ifd)
    except TifftoolsError as exc:
        return _export_isolation_result(excludePages, UNVERIFIABLE, reason=str(exc))
    overlap = _find_overlap(keptRanges, excludedRanges)
    if overlap:
        (start, end), keptIfdOffset, excludedIfdOffset = overlap
        return _export_isolation_result(
            excludePages, OVERLAP, keptIfdOffset=keptIfdOffset,
            excludedIfdOffset=excludedIfdOffset, overlapRange=(start, end))
    return _export_isolation_result(excludePages, EXPORTABLE)
