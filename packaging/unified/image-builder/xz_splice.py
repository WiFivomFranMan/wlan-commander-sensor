"""Replace a byte range inside a multi-block .xz image without recompressing the rest.

Release factory images are compressed with `xz -T4 -3`, which cuts the stream into
independent 12 MiB blocks. A block can be decoded and re-encoded on its own, and the
stream index only records each block's sizes. So patching the CONFIGFS region
(32-48 MiB, blocks 3-4) means: decode those blocks, patch, encode them as one new
block, copy every other block's compressed bytes verbatim, and write a new index and
footer. About 0.6 MB is decompressed instead of 15 GB, and nothing is written to disk
except the output. The same steps would fit in a browser.

Format reference: The .xz File Format, version 1.2.1 (tukaani.org/xz/xz-file-format.txt),
sections 2.1 (stream header/footer), 3 (blocks) and 4 (index).
Only a single stream is accepted (release images are single-stream); trailing stream
padding is allowed.
"""
import binascii
import hashlib
import lzma
import os
import struct

MAGIC = b'\xfd7zXZ\x00'
FOOTER_MAGIC = b'YZ'
CHECK_SIZES = {0x00: 0, 0x01: 4, 0x04: 8, 0x0a: 32}
CHECK_IDS = {0x00: lzma.CHECK_NONE, 0x01: lzma.CHECK_CRC32, 0x04: lzma.CHECK_CRC64, 0x0a: lzma.CHECK_SHA256}
COPY_CHUNK = 8 * 1024 * 1024


class XzFormatError(ValueError):
    pass


def _crc32(data):
    return binascii.crc32(data) & 0xffffffff


def _round4(value):
    return (value + 3) & ~3


def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data, pos):
    value = 0
    for shift in range(0, 63, 7):
        if pos >= len(data):
            raise XzFormatError('truncated index')
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            if byte == 0 and shift:
                raise XzFormatError('non-minimal varint in index')
            return value, pos
    raise XzFormatError('varint too long')


def _flags_bytes(check_id):
    return bytes((0, check_id))


def stream_header(check_id):
    flags = _flags_bytes(check_id)
    return MAGIC + flags + struct.pack('<I', _crc32(flags))


def encode_index(records):
    body = bytearray(b'\x00') + _varint(len(records))
    for unpadded, uncompressed in records:
        body += _varint(unpadded) + _varint(uncompressed)
    body += b'\x00' * (_round4(len(body)) - len(body))
    return bytes(body) + struct.pack('<I', _crc32(bytes(body)))


def stream_footer(index_size, check_id):
    backward = index_size // 4 - 1
    tail = struct.pack('<I', backward) + _flags_bytes(check_id)
    return struct.pack('<I', _crc32(tail)) + tail + FOOTER_MAGIC


class Layout:
    """Parsed single-stream layout: block extents in the file and in the output."""

    def __init__(self, check_id, blocks, file_size):
        self.check_id = check_id
        self.blocks = blocks  # list of dicts: offset, total, unpadded, uncompressed, out_offset
        self.file_size = file_size

    @property
    def uncompressed_size(self):
        last = self.blocks[-1]
        return last['out_offset'] + last['uncompressed']


def parse(fd):
    """Read only the stream header, footer and index; never decode block data."""
    size = os.fstat(fd).st_size
    header = os.pread(fd, 12, 0)
    if len(header) != 12 or header[:6] != MAGIC:
        raise XzFormatError('not an .xz file')
    if header[6] != 0 or header[7] not in CHECK_SIZES:
        raise XzFormatError('unsupported stream flags')
    if struct.unpack('<I', header[8:12])[0] != _crc32(header[6:8]):
        raise XzFormatError('stream header CRC mismatch')
    check_id = header[7]
    end = size
    while end >= 4 and os.pread(fd, 4, end - 4) == b'\x00\x00\x00\x00':
        end -= 4  # stream padding
    footer = os.pread(fd, 12, end - 12)
    if len(footer) != 12 or footer[10:12] != FOOTER_MAGIC:
        raise XzFormatError('stream footer not found')
    if struct.unpack('<I', footer[:4])[0] != _crc32(footer[4:10]):
        raise XzFormatError('stream footer CRC mismatch')
    if footer[8:10] != header[6:8]:
        raise XzFormatError('header and footer flags differ')
    index_size = (struct.unpack('<I', footer[4:8])[0] + 1) * 4
    index_start = end - 12 - index_size
    if index_start < 12:
        raise XzFormatError('index outside the stream')
    index = os.pread(fd, index_size, index_start)
    if index[0] != 0:
        raise XzFormatError('index indicator missing')
    if struct.unpack('<I', index[-4:])[0] != _crc32(index[:-4]):
        raise XzFormatError('index CRC mismatch')
    count, pos = _read_varint(index, 1)
    blocks = []
    offset = 12
    out_offset = 0
    for _ in range(count):
        unpadded, pos = _read_varint(index, pos)
        uncompressed, pos = _read_varint(index, pos)
        total = _round4(unpadded)
        blocks.append(dict(offset=offset, total=total, unpadded=unpadded,
                           uncompressed=uncompressed, out_offset=out_offset))
        offset += total
        out_offset += uncompressed
    if any(index[pos:-4]):
        raise XzFormatError('index padding is not zero')
    if offset != index_start:
        raise XzFormatError('more than one stream, or blocks do not tile the stream')
    if not blocks:
        raise XzFormatError('empty stream')
    return Layout(check_id, blocks, size)


def covering(layout, start, end):
    """Indices [first, last] of the blocks that hold uncompressed bytes [start, end)."""
    if not 0 <= start < end <= layout.uncompressed_size:
        raise XzFormatError('patch range outside the image')
    first = next(i for i, b in enumerate(layout.blocks) if b['out_offset'] + b['uncompressed'] > start)
    last = next(i for i, b in enumerate(layout.blocks) if b['out_offset'] + b['uncompressed'] >= end)
    return first, last


def decode_blocks(fd, layout, first, last):
    """Decode a contiguous run of blocks by wrapping them in a minimal stream."""
    chosen = layout.blocks[first:last + 1]
    raw = bytearray()
    for block in chosen:
        raw += os.pread(fd, block['total'], block['offset'])
    index = encode_index([(b['unpadded'], b['uncompressed']) for b in chosen])
    stream = stream_header(layout.check_id) + bytes(raw) + index + stream_footer(len(index), layout.check_id)
    data = lzma.decompress(stream, format=lzma.FORMAT_XZ)
    if len(data) != sum(b['uncompressed'] for b in chosen):
        raise XzFormatError('decoded block length differs from the index')
    return data


def encode_block(data, check_id, preset=3):
    """Encode data as exactly one xz block; return (block_bytes, unpadded, uncompressed)."""
    stream = lzma.compress(data, format=lzma.FORMAT_XZ, check=CHECK_IDS[check_id], preset=preset)
    fd = _memfd(stream)  # reuse the same parser the source goes through
    try:
        inner = parse(fd)
    finally:
        os.close(fd)
    if len(inner.blocks) != 1:
        raise XzFormatError('encoder produced more than one block')
    block = inner.blocks[0]
    return stream[block['offset']:block['offset'] + block['total']], block['unpadded'], block['uncompressed']


def _memfd(data):
    import tempfile
    handle = tempfile.TemporaryFile()
    handle.write(data)
    handle.flush()
    fd = os.dup(handle.fileno())
    handle.close()
    return fd


def splice(src_path, dst_path, start, patch):
    """Write dst = src with uncompressed bytes [start, start+len(patch)) replaced.

    Returns a receipt with the output sha256, the blocks replaced and the head bytes
    decoded. The output is a fresh file opened exclusively; src is never modified."""
    end = start + len(patch)
    with open(src_path, 'rb') as src:
        fd = src.fileno()
        layout = parse(fd)
        first, last = covering(layout, start, end)
        original = decode_blocks(fd, layout, first, last)
        base = layout.blocks[first]['out_offset']
        patched = bytearray(original)
        patched[start - base:end - base] = patch
        block, unpadded, uncompressed = encode_block(bytes(patched), layout.check_id)
        records = [(b['unpadded'], b['uncompressed']) for b in layout.blocks[:first]]
        records.append((unpadded, uncompressed))
        records += [(b['unpadded'], b['uncompressed']) for b in layout.blocks[last + 1:]]
        digest = hashlib.sha256()
        out_fd = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(out_fd, 'wb') as out:
                def emit(data):
                    out.write(data)
                    digest.update(data)

                def copy(offset, length):
                    while length:
                        chunk = os.pread(fd, min(COPY_CHUNK, length), offset)
                        if not chunk:
                            raise XzFormatError('source truncated while copying')
                        emit(chunk)
                        offset += len(chunk)
                        length -= len(chunk)

                emit(stream_header(layout.check_id))
                head = layout.blocks[:first]
                if head:
                    copy(head[0]['offset'], head[-1]['offset'] + head[-1]['total'] - head[0]['offset'])
                emit(block)
                tail = layout.blocks[last + 1:]
                if tail:
                    copy(tail[0]['offset'], tail[-1]['offset'] + tail[-1]['total'] - tail[0]['offset'])
                index = encode_index(records)
                emit(index)
                emit(stream_footer(len(index), layout.check_id))
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            os.unlink(dst_path)
            raise
    return dict(output_sha256=digest.hexdigest(), blocks_replaced=[first + 1, last + 1],
                blocks_total=len(layout.blocks), decoded_bytes=len(original),
                uncompressed_bytes=layout.uncompressed_size,
                original_head_sha256=hashlib.sha256(original).hexdigest(),
                patched_head_sha256=hashlib.sha256(bytes(patched)).hexdigest())


def read_range(path, start, length):
    """Decode only the blocks that cover [start, start+length)."""
    with open(path, 'rb') as src:
        layout = parse(src.fileno())
        first, last = covering(layout, start, start + length)
        data = decode_blocks(src.fileno(), layout, first, last)
        base = layout.blocks[first]['out_offset']
        return data[start - base:start - base + length]
