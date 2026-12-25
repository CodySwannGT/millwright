"""Read an authenticated backup. The writer still produces gzip for every recipient."""
import contextlib
import shutil
import tarfile
import zlib

from core import Error, require


MAGIC = bytes.fromhex("28b52ffd")
BLOCK = 128 * 1024


def decoder():
    """Use libzstd's stable streaming interface. Only a compact restore needs the library."""
    import ctypes as c
    import ctypes.util

    class Buffer(c.Structure):
        _fields_ = [("data", c.c_void_p), ("size", c.c_size_t), ("pos", c.c_size_t)]

    try:
        library = ctypes.util.find_library("zstd")
        require(library, "ZSTD_REQUIRED")
        z = c.CDLL(library)
        for name, result, args in (
            ("ZSTD_createDStream", c.c_void_p, []),
            ("ZSTD_freeDStream", c.c_size_t, [c.c_void_p]),
            ("ZSTD_initDStream", c.c_size_t, [c.c_void_p]),
            ("ZSTD_DCtx_setParameter", c.c_size_t, [c.c_void_p, c.c_int, c.c_int]),
            ("ZSTD_decompressStream", c.c_size_t, [c.c_void_p, c.POINTER(Buffer), c.POINTER(Buffer)]),
            ("ZSTD_isError", c.c_uint, [c.c_size_t]),
        ):
            function = getattr(z, name)
            function.restype, function.argtypes = result, args
    except (OSError, AttributeError) as exc:
        raise Error("ZSTD_REQUIRED") from exc
    return z, Buffer


def library_frame(data):
    """Stop at the first complete frame and reject any bytes left in memory or on disk."""
    import ctypes as c

    z, buffer = decoder()
    src, dst = c.create_string_buffer(BLOCK), c.create_string_buffer(BLOCK)
    stream = z.ZSTD_createDStream()
    require(stream, "ZSTD_REQUIRED")
    try:
        require(not z.ZSTD_isError(z.ZSTD_initDStream(stream)), "ZSTD_REQUIRED")
        # ZSTD_d_windowLogMax in the public zstd.h API. Limit the history window to 256 MiB.
        require(not z.ZSTD_isError(z.ZSTD_DCtx_setParameter(stream, 100, 28)), "ZSTD_REQUIRED")
        incoming = buffer(c.addressof(src), 0, 0)
        while True:
            if incoming.pos == incoming.size:
                incoming = buffer(c.addressof(src), data.readinto(src), 0)
            before = incoming.pos
            out = buffer(c.addressof(dst), BLOCK, 0)
            remaining = z.ZSTD_decompressStream(stream, c.byref(out), c.byref(incoming))
            require(not z.ZSTD_isError(remaining), "INVALID_BACKUP")
            if out.pos:
                yield dst[:out.pos]
            if not remaining:
                require(incoming.pos == incoming.size and not data.read(1), "INVALID_BACKUP")
                return
            require(out.pos or incoming.pos > before, "INVALID_BACKUP")
    finally:
        z.ZSTD_freeDStream(stream)


def compact(data):
    try:
        from compression import zstd
    except ImportError:
        yield from library_frame(data)
        return
    try:
        stream = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 28})
        while not stream.eof:
            feeding = stream.needs_input
            block = data.read(BLOCK) if feeding else b""
            require(block or not feeding, "INVALID_BACKUP")
            out = stream.decompress(block, BLOCK)
            # A full output block can leave a decoder waiting for an empty drain. That
            # call can return no bytes while requesting the next block of input.
            require(feeding or out or stream.needs_input or stream.eof, "INVALID_BACKUP")
            if out:
                yield out
        require(not stream.unused_data and not data.read(1), "INVALID_BACKUP")
    except zstd.ZstdError as exc:
        raise Error("INVALID_BACKUP") from exc


def legacy(data):
    # GzipFile transparently chains members and a tar reader can return before the gzip trailer.
    stream = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        while not stream.eof:
            block = stream.unconsumed_tail or data.read(BLOCK)
            out = stream.decompress(block, BLOCK)
            require(out or len(block) > len(stream.unconsumed_tail) or stream.eof, "INVALID_BACKUP")
            if out:
                yield out
        require(not stream.unused_data and not data.read(1), "INVALID_BACKUP")
    except zlib.error as exc:
        raise Error("INVALID_BACKUP") from exc


class Frame:
    """Account for bytes the tar parser consumes in advance, including the end of the archive."""

    def __init__(self, chunks, limit):
        self.chunks = chunks
        self.limit = limit
        self.total = self.last = 0

    def read(self, size):
        block = next(self.chunks, b"")
        require(len(block) <= size and self.total + len(block) <= self.limit, "INVALID_BACKUP")
        end = len(block.rstrip(b"\0"))
        if end:
            self.last = self.total + end
        self.total += len(block)
        return block

    def finish(self, end):
        # Complete the checksum and frame even when tarfile has stopped at the first null header.
        while self.read(BLOCK):
            require(self.total <= end + 1024 + tarfile.RECORDSIZE, "INVALID_BACKUP")
        require(0 < end and self.last <= end and self.total % 512 == 0
                and end + 1024 <= self.total < end + 1024 + tarfile.RECORDSIZE, "INVALID_BACKUP")


@contextlib.contextmanager
def contents(path):
    """Validate exactly one compressed tar before opening the writer fence."""
    with path.open("rb", buffering=0) as data:
        header = data.read(5)
        data.seek(0)
        if header[:4] == MAGIC:
            require(len(header) == 5 and header[4] & 4, "INVALID_BACKUP")  # Content checksum required.
            frames = compact(data)
        else:
            frames = legacy(data)
        with contextlib.closing(frames) as chunks:
            frame = Frame(chunks, shutil.disk_usage(path.parent).free)
            try:
                with tarfile.open(fileobj=frame, mode="r|", bufsize=BLOCK) as archive:
                    yield archive
                    frame.finish(archive.offset)
            except (tarfile.TarError, EOFError) as exc:
                raise Error("INVALID_BACKUP") from exc
