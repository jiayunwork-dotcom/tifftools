"""Generate local uncompressed TIFF/BigTIFF fixtures for endian-swap tests."""
import os
import struct

OUT = '/workspace/scratch/fixtures'
os.makedirs(OUT, exist_ok=True)


def build_tiff(path, big_endian, bigtiff, width, height, bits, samples,
               rows_per_strip=None, tiles=None, subifd=None, extra_tags=None,
               photometric=1):
    """Build a minimal uncompressed TIFF with known pixel values."""
    bom = '>' if big_endian else '<'
    sample_width = bits // 8
    values = (list(range(samples)) * (width * height))
    values = [v % (65536 if bits == 16 else 256) for v in values]
    if bits == 16:
        pixel = b''.join(struct.pack(bom + 'H', v) for v in values)
    else:
        pixel = bytes(values)
    rows_per_strip = rows_per_strip or height
    if tiles:
        tw, th = tiles
        ntx = (width + tw - 1) // tw
        nty = (height + th - 1) // th
        nblocks = ntx * nty
        block_sizes = [tw * th * samples * sample_width] * nblocks
        offsets_tag, counts_tag = 324, 325
    else:
        nblocks = max(1, (height + rows_per_strip - 1) // rows_per_strip)
        block_sizes = []
        for b in range(nblocks):
            rows = min(rows_per_strip, height - b * rows_per_strip)
            block_sizes.append(width * samples * sample_width * rows)
        offsets_tag, counts_tag = 273, 279
    ptrsize = 8 if bigtiff else 4
    entrylen = 20 if bigtiff else 12
    headerlen = 16 if bigtiff else 8
    tags = [
        (256, 4, 1, [width]),
        (257, 4, 1, [height]),
        (258, 3, samples, [bits] * samples),
        (259, 3, 1, [1]),
        (262, 3, 1, [photometric]),
        (277, 3, 1, [samples]),
        (278, 3, 1, [th if tiles else rows_per_strip]),
        (339, 3, samples, [1] * samples),
        (offsets_tag, 16 if bigtiff else 4, nblocks, [0] * nblocks),
        (counts_tag, 16 if bigtiff else 4, nblocks, list(block_sizes)),
    ]
    if tiles:
        tags += [(322, 3, 1, [tw]), (323, 3, 1, [th])]
    if extra_tags:
        tags.extend(extra_tags)
    if subifd:
        tags.append((330, 18 if bigtiff else 13, 1, ['SUBIFD']))
    tags.sort()
    ifdlen = (8 if bigtiff else 2) + entrylen * len(tags) + ptrsize
    pixel_offsets = []
    pos = headerlen
    for block_bytes in block_sizes:
        pixel_offsets.append(pos)
        pos += block_bytes
    sub_offset = pos + ifdlen if subifd else None
    main_offset = pos
    blob = bytearray()
    if bigtiff:
        blob += (b'MM' if big_endian else b'II') + struct.pack(
            bom + 'HHHQ', 0x2B, 8, 0, main_offset)
    else:
        blob += (b'MM' if big_endian else b'II') + struct.pack(
            bom + 'HL', 0x2A, main_offset)
    cursor = 0
    for block_bytes in block_sizes:
        blob += pixel[cursor:cursor + block_bytes]
        cursor += block_bytes
    assert len(blob) == main_offset

    def pack_inline(datatype, vals):
        if datatype == 3:
            raw = struct.pack(bom + 'H' * len(vals), *vals)
        elif datatype == 4:
            raw = struct.pack(bom + 'L' * len(vals), *vals)
        elif datatype in (13, 16, 17, 18):
            raw = struct.pack(bom + 'Q' * len(vals), *vals)
        else:
            raise ValueError(datatype)
        if len(raw) <= ptrsize:
            return raw + b'\x00' * (ptrsize - len(raw)), None
        return None, raw

    external = bytearray()

    def build_ifd(tag_list, next_off):
        nonlocal external
        rec = struct.pack(bom + ('Q' if bigtiff else 'H'), len(tag_list))
        for tag, datatype, count, vals in tag_list:
            if vals == ['SUBIFD']:
                vals, datatype, count = [sub_offset], 18 if bigtiff else 13, 1
            if tag == offsets_tag:
                vals, datatype, count = list(pixel_offsets), 16 if bigtiff else 4, nblocks
            if tag == counts_tag:
                vals, datatype, count = list(block_sizes), 16 if bigtiff else 4, nblocks
            inline, raw = pack_inline(datatype, vals)
            if raw is not None:
                ext_pos = main_offset + 2 * ifdlen + len(external) if subifd else \
                    main_offset + ifdlen + len(external)
                external += raw
                value_field = struct.pack(bom + ('Q' if bigtiff else 'L'), ext_pos)
            else:
                value_field = inline
            rec += struct.pack(
                bom + 'HH' + ('Q' if bigtiff else 'L'), tag, datatype, count) + value_field
        rec += struct.pack(bom + ('Q' if bigtiff else 'L'), next_off)
        return rec

    if subifd:
        blob += build_ifd(subifd, 0)
    blob += build_ifd(tags, 0)
    blob += external
    with open(path, 'wb') as f:
        f.write(blob)
    return values


if __name__ == '__main__':
    for be in (False, True):
        tag = 'be' if be else 'le'
        build_tiff(os.path.join(OUT, f'u16-{tag}.tif'), be, False,
                   8, 8, 16, 2, rows_per_strip=4)
        build_tiff(os.path.join(OUT, f'u8-{tag}.tif'), be, False, 8, 8, 8, 1)
        build_tiff(os.path.join(OUT, f'u16-{tag}-bigtiff.tif'), be, True,
                   8, 8, 16, 2, rows_per_strip=4)
        build_tiff(os.path.join(OUT, f'u16-{tag}-tile.tif'), be, False,
                   8, 8, 16, 1, tiles=(8, 4))
    print(sorted(os.listdir(OUT)))
