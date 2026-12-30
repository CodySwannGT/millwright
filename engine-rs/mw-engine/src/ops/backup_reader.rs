//! `engine/backup_reader.py`: read an authenticated backup. The writer still produces gzip for
//! every recipient. Helper-only: `ops.restore` calls `contents`.
//!
//! Exactness: gzip goes through the system zlib (the library Python's `zlib` module wraps) with
//! the same call pattern as `zlib.decompressobj().decompress(data, max_length)`, including
//! CPython's output block sizes; zstd goes through libzstd 1.5.7 (`zstd-safe`), driven as
//! `compression.zstd.ZstdDecompressor` drives it. The tar reader is a port of the parts of
//! Python's `tarfile` that mode `r|` uses: `_Stream`, `TarInfo.frombuf`, `_proc_*`, `next` and
//! `extractfile`. Member names stay bytes, which is what `surrogateescape` names encode to.
//! Header chains nested deeper than `MAX_NESTING` stay with Python (its recursion limit),
//! as do numbers in pax records that need Unicode digits or more than 128 bits (FALLBACK).
//! `library_frame` (the ctypes path for Pythons without `compression.zstd`) is not ported: the
//! engine runs on Python 3.14, where `compact` always has the module.
//!
//! zstd-safe: libzstd 1.5.7's streaming decoder, the library behind Python's `compression.zstd`.

use mw_store::{Error, FALLBACK, require};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::raw::{c_char, c_int, c_uint, c_ulong, c_void};
use std::path::Path;

pub const MAGIC: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];
pub const BLOCK: usize = 128 * 1024;
const BLOCKSIZE: usize = 512;
const RECORDSIZE: i128 = 512 * 20;
/// Nested GNU long-name and pax headers beyond this depth stay with Python, whose recursion
/// limit (about 330 levels, less the caller's frames) ends such chains.
const MAX_NESTING: usize = 100;

fn invalid() -> Error {
    Error::new("INVALID_BACKUP", "")
}

fn os(e: std::io::Error) -> Error {
    crate::py::os_error(&e)
}

/// `FileIO.read(n)`: one read call, retried on EINTR as Python does.
fn read_once(file: &mut File, n: usize) -> Result<Vec<u8>, Error> {
    let mut buf = vec![0u8; n];
    loop {
        match file.read(&mut buf) {
            Ok(k) => {
                buf.truncate(k);
                return Ok(buf);
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(os(e)),
        }
    }
}

/// CPython's `_BlocksOutputBuffer` block sizes (Include/internal/pycore_blocks_output_buffer.h).
const BUFFER_BLOCK_SIZE: [usize; 17] = [
    32 << 10,
    64 << 10,
    256 << 10,
    1 << 20,
    4 << 20,
    8 << 20,
    16 << 20,
    16 << 20,
    32 << 20,
    32 << 20,
    32 << 20,
    32 << 20,
    64 << 20,
    64 << 20,
    128 << 20,
    128 << 20,
    256 << 20,
];

/// The next output block for a buffer of `blocks` blocks and `allocated` bytes, capped by
/// `max_length` as `_BlocksOutputBuffer_InitAndGrow` and `_Grow` cap it.
fn next_block(blocks: usize, allocated: usize, max_length: usize) -> usize {
    let size = BUFFER_BLOCK_SIZE[blocks.min(BUFFER_BLOCK_SIZE.len() - 1)];
    size.min(max_length - allocated)
}

#[repr(C)]
struct ZStream {
    next_in: *const u8,
    avail_in: c_uint,
    total_in: c_ulong,
    next_out: *mut u8,
    avail_out: c_uint,
    total_out: c_ulong,
    msg: *const c_char,
    state: *mut c_void,
    zalloc: *const c_void,
    zfree: *const c_void,
    opaque: *mut c_void,
    data_type: c_int,
    adler: c_ulong,
    reserved: c_ulong,
}

const Z_OK: c_int = 0;
const Z_STREAM_END: c_int = 1;
const Z_BUF_ERROR: c_int = -5;
const Z_SYNC_FLUSH: c_int = 2;

#[link(name = "z")]
unsafe extern "C" {
    fn zlibVersion() -> *const c_char;
    fn inflateInit2_(
        strm: *mut ZStream,
        window_bits: c_int,
        version: *const c_char,
        stream_size: c_int,
    ) -> c_int;
    fn inflate(strm: *mut ZStream, flush: c_int) -> c_int;
    fn inflateEnd(strm: *mut ZStream) -> c_int;
}

/// `zlib.decompressobj(16 + zlib.MAX_WBITS)`: a gzip stream of one member.
struct Inflater {
    z: Box<ZStream>,
    eof: bool,
    unused_data: Vec<u8>,
    unconsumed_tail: Vec<u8>,
}

impl Inflater {
    fn new() -> Result<Self, Error> {
        let mut z = Box::new(ZStream {
            next_in: std::ptr::null(),
            avail_in: 0,
            total_in: 0,
            next_out: std::ptr::null_mut(),
            avail_out: 0,
            total_out: 0,
            msg: std::ptr::null(),
            state: std::ptr::null_mut(),
            zalloc: std::ptr::null(),
            zfree: std::ptr::null(),
            opaque: std::ptr::null_mut(),
            data_type: 0,
            adler: 0,
            reserved: 0,
        });
        #[allow(unsafe_code)]
        // SAFETY: `z` is a zeroed, heap-pinned z_stream with default allocators; the version and
        // size let zlib check the layout.
        let err = unsafe {
            inflateInit2_(
                &mut *z,
                16 + 15,
                zlibVersion(),
                std::mem::size_of::<ZStream>() as c_int,
            )
        };
        if err != Z_OK {
            // Python raises zlib.error (or MemoryError) creating the object.
            return Err(Error::raised("error"));
        }
        Ok(Inflater {
            z,
            eof: false,
            unused_data: Vec::new(),
            unconsumed_tail: Vec::new(),
        })
    }

    /// `Decompress.decompress(data, max_length)`; `Err(())` is `zlib.error`.
    fn decompress(&mut self, data: &[u8], max_length: usize) -> Result<Vec<u8>, ()> {
        let mut out = vec![0u8; max_length];
        let mut blocks = 0;
        let mut allocated = next_block(blocks, 0, max_length);
        blocks += 1;
        let z = &mut *self.z;
        z.next_out = out.as_mut_ptr();
        z.avail_out = allocated as c_uint;
        z.next_in = data.as_ptr();
        // `arrange_input_buffer`: inputs here never exceed UINT_MAX.
        z.avail_in = data.len() as c_uint;
        let mut err = Z_OK;
        // All input is given at once (`ibuflen` is then 0), so the outer loop of CPython's
        // `zlib_Decompress_decompress_impl` runs once.
        loop {
            if z.avail_out == 0 {
                if allocated == max_length {
                    break;
                }
                let size = next_block(blocks, allocated, max_length);
                blocks += 1;
                #[allow(unsafe_code)]
                // SAFETY: `allocated < max_length == out.len()`.
                {
                    z.next_out = unsafe { out.as_mut_ptr().add(allocated) };
                }
                z.avail_out = size as c_uint;
                allocated += size;
            }
            #[allow(unsafe_code)]
            // SAFETY: next_in/next_out point into `data` and `out`, which outlive the call,
            // with the lengths given in avail_in/avail_out.
            {
                err = unsafe { inflate(z, Z_SYNC_FLUSH) };
            }
            if !matches!(err, Z_OK | Z_BUF_ERROR | Z_STREAM_END) || z.avail_out != 0 {
                break;
            }
        }
        let produced = allocated - z.avail_out as usize;
        // `save_unconsumed_input`: what follows `next_in`, which the end of the stream leaves
        // in place while it clears `avail_in`.
        let left = &data[data.len() - z.avail_in as usize..];
        if err == Z_STREAM_END && z.avail_in > 0 {
            self.unused_data.extend_from_slice(left);
            z.avail_in = 0;
        }
        if z.avail_in > 0 || !self.unconsumed_tail.is_empty() {
            self.unconsumed_tail = left.to_vec();
        }
        if err == Z_STREAM_END {
            self.eof = true;
        } else if err != Z_OK && err != Z_BUF_ERROR {
            return Err(());
        }
        out.truncate(produced);
        Ok(out)
    }
}

impl Drop for Inflater {
    fn drop(&mut self) {
        #[allow(unsafe_code)]
        // SAFETY: the stream was initialised by inflateInit2_ and is ended once.
        unsafe {
            inflateEnd(&mut *self.z);
        }
    }
}

/// `compression.zstd.ZstdDecompressor(options={window_log_max: 28})`.
struct Zstd {
    dctx: zstd_safe::DCtx<'static>,
    eof: bool,
    needs_input: bool,
    input: Vec<u8>,
}

impl Zstd {
    fn new() -> Result<Self, Error> {
        let mut dctx = zstd_safe::DCtx::create();
        dctx.set_parameter(zstd_safe::DParameter::WindowLogMax(28))
            .map_err(|_| Error::raised("ZstdError"))?;
        Ok(Zstd {
            dctx,
            eof: false,
            needs_input: true,
            input: Vec::new(),
        })
    }

    /// `stream_decompress` and `decompress_buf`; `Err(())` is `ZstdError`.
    fn decompress(&mut self, data: &[u8], max_length: usize) -> Result<Vec<u8>, ()> {
        let mut source = std::mem::take(&mut self.input);
        source.extend_from_slice(data);
        let mut input = zstd_safe::InBuffer::around(&source);
        let mut out = vec![0u8; max_length];
        let mut blocks = 0;
        let mut allocated = next_block(blocks, 0, max_length);
        blocks += 1;
        let mut start = 0;
        let mut produced;
        let result = loop {
            let mut window = zstd_safe::OutBuffer::around(&mut out[start..allocated]);
            let ret = self.dctx.decompress_stream(&mut window, &mut input);
            let written = window.pos();
            produced = start + written;
            let ret = match ret {
                Ok(r) => r,
                Err(_) => break Err(()),
            };
            if ret == 0 {
                self.eof = true;
                break Ok(());
            }
            if produced == allocated {
                if allocated == max_length {
                    break Ok(());
                }
                start = allocated;
                allocated += next_block(blocks, allocated, max_length);
                blocks += 1;
            } else if input.pos == source.len() {
                break Ok(());
            } else {
                start = produced;
            }
        };
        if result.is_err() {
            // Python resets the session; the caller stops at the error.
            self.eof = false;
            self.needs_input = true;
            self.input.clear();
            return Err(());
        }
        out.truncate(produced);
        if input.pos == source.len() {
            self.needs_input = !(produced == max_length || self.eof);
        } else {
            self.needs_input = false;
            self.input = source[input.pos..].to_vec();
        }
        Ok(out)
    }
}

/// The decompressed chunks: `legacy(data)` or `compact(data)`, as a generator that, once it has
/// finished or raised, yields nothing more.
enum Chunks {
    Legacy(File, Inflater),
    Compact(File, Zstd),
    Done,
}

impl Chunks {
    fn next(&mut self) -> Result<Option<Vec<u8>>, Error> {
        let result = self.step();
        if !matches!(result, Ok(Some(_))) {
            *self = Chunks::Done;
        }
        result
    }

    fn step(&mut self) -> Result<Option<Vec<u8>>, Error> {
        match self {
            Chunks::Done => Ok(None),
            Chunks::Legacy(data, stream) => {
                // GzipFile transparently chains members and a tar reader can return before the
                // gzip trailer.
                while !stream.eof {
                    let block = if stream.unconsumed_tail.is_empty() {
                        read_once(data, BLOCK)?
                    } else {
                        stream.unconsumed_tail.clone()
                    };
                    let out = stream.decompress(&block, BLOCK).map_err(|()| invalid())?;
                    require(
                        !out.is_empty() || block.len() > stream.unconsumed_tail.len() || stream.eof,
                        "INVALID_BACKUP",
                        "",
                    )?;
                    if !out.is_empty() {
                        return Ok(Some(out));
                    }
                }
                require(
                    stream.unused_data.is_empty() && read_once(data, 1)?.is_empty(),
                    "INVALID_BACKUP",
                    "",
                )?;
                Ok(None)
            }
            Chunks::Compact(data, stream) => {
                while !stream.eof {
                    let feeding = stream.needs_input;
                    let block = if feeding {
                        read_once(data, BLOCK)?
                    } else {
                        Vec::new()
                    };
                    require(!block.is_empty() || !feeding, "INVALID_BACKUP", "")?;
                    let out = stream.decompress(&block, BLOCK).map_err(|()| invalid())?;
                    // A full output block can leave a decoder waiting for an empty drain. That
                    // call can return no bytes while requesting the next block of input.
                    require(
                        feeding || !out.is_empty() || stream.needs_input || stream.eof,
                        "INVALID_BACKUP",
                        "",
                    )?;
                    if !out.is_empty() {
                        return Ok(Some(out));
                    }
                }
                require(
                    stream.input.is_empty() && read_once(data, 1)?.is_empty(),
                    "INVALID_BACKUP",
                    "",
                )?;
                Ok(None)
            }
        }
    }
}

/// Account for bytes the tar parser consumes in advance, including the end of the archive.
struct Frame {
    chunks: Chunks,
    limit: u128,
    total: i128,
    last: i128,
}

impl Frame {
    fn read(&mut self, size: usize) -> Result<Vec<u8>, Error> {
        let block = self.chunks.next()?.unwrap_or_default();
        require(
            block.len() <= size && (self.total + block.len() as i128) as u128 <= self.limit,
            "INVALID_BACKUP",
            "",
        )?;
        let end = block.iter().rposition(|b| *b != 0).map_or(0, |i| i + 1);
        if end > 0 {
            self.last = self.total + end as i128;
        }
        self.total += block.len() as i128;
        Ok(block)
    }

    fn finish(&mut self, end: i128) -> Result<(), Error> {
        // Complete the checksum and frame even when tarfile has stopped at the first null header.
        while !self.read(BLOCK)?.is_empty() {
            require(self.total <= end + 1024 + RECORDSIZE, "INVALID_BACKUP", "")?;
        }
        require(
            0 < end
                && self.last <= end
                && self.total % 512 == 0
                && end + 1024 <= self.total
                && self.total < end + 1024 + RECORDSIZE,
            "INVALID_BACKUP",
            "",
        )
    }
}

/// Why a tar step failed: one of `tarfile`'s exceptions, or anything else Python raises
/// through it unchanged.
#[derive(Debug)]
enum Tar {
    Empty,
    Truncated,
    Eof,
    Invalid,
    Subsequent,
    Read,
    Stream,
    Raise(Error),
}

impl From<Error> for Tar {
    fn from(e: Error) -> Self {
        Tar::Raise(e)
    }
}

impl Tar {
    fn is_header(&self) -> bool {
        matches!(
            self,
            Tar::Empty | Tar::Truncated | Tar::Eof | Tar::Invalid | Tar::Subsequent
        )
    }

    /// `except (tarfile.TarError, EOFError)` in `contents`.
    fn into_error(self) -> Error {
        match self {
            Tar::Raise(e) => e,
            _ => invalid(),
        }
    }
}

/// `_Stream` in mode `r|` without compression, over the frame.
struct Stream {
    frame: Frame,
    buf: Vec<u8>,
    pos: u128,
    /// The frame has returned no bytes: every later read returns none.
    ended: bool,
}

impl Stream {
    fn tell(&self) -> u128 {
        self.pos
    }

    /// `_Stream.read(size)` (`__read`): up to `size` bytes, fewer only at the end.
    fn read(&mut self, size: u128) -> Result<Vec<u8>, Error> {
        let mut t = std::mem::take(&mut self.buf);
        while (t.len() as u128) < size && !self.ended {
            let b = self.frame.read(BLOCK)?;
            if b.is_empty() {
                self.ended = true;
                break;
            }
            t.extend_from_slice(&b);
        }
        if (t.len() as u128) > size {
            self.buf = t.split_off(size as usize);
        }
        self.pos += t.len() as u128;
        Ok(t)
    }

    /// `_Stream.seek(pos)`: forward only, in `bufsize` reads. Once the frame is exhausted the
    /// remaining reads return nothing, so they are skipped (Python would spin through them).
    fn seek(&mut self, pos: i128) -> Result<(), Tar> {
        if pos < self.pos as i128 {
            return Err(Tar::Stream);
        }
        let distance = (pos - self.pos as i128) as u128;
        let (blocks, remainder) = (distance / BLOCK as u128, distance % BLOCK as u128);
        let mut i = 0;
        while i < blocks && !(self.ended && self.buf.is_empty()) {
            self.read(BLOCK as u128)?;
            i += 1;
        }
        self.read(remainder)?;
        Ok(())
    }
}

/// The old GNU sparse header: (structs, isextended, origsize).
type SparseStructs = (Vec<(i128, i128)>, bool, i128);

/// An archive member, as `TarInfo` holds it. Names are the raw header bytes.
#[derive(Debug, Clone, PartialEq)]
pub struct Member {
    pub name: Vec<u8>,
    pub mode: i128,
    pub kind: u8,
    pub size: i128,
    pub linkname: Vec<u8>,
    pub offset_data: u128,
    pub sparse: Option<Vec<(i128, i128)>>,
    sparse_structs: Option<SparseStructs>,
}

const SUPPORTED_TYPES: &[u8] = b"0\x0012576734LKS";
const REGULAR_TYPES: &[u8] = b"0\x007S";
const GNU_TYPES: &[u8] = b"LKS";

impl Member {
    pub fn isreg(&self) -> bool {
        REGULAR_TYPES.contains(&self.kind)
    }

    pub fn isfile(&self) -> bool {
        self.isreg()
    }

    pub fn isdir(&self) -> bool {
        self.kind == b'5'
    }

    pub fn issym(&self) -> bool {
        self.kind == b'2'
    }

    pub fn islnk(&self) -> bool {
        self.kind == b'1'
    }

    pub fn issparse(&self) -> bool {
        self.sparse.is_some()
    }

    fn supported(&self) -> bool {
        SUPPORTED_TYPES.contains(&self.kind)
    }
}

fn rstrip_slash(s: &mut Vec<u8>) {
    while s.last() == Some(&b'/') {
        s.pop();
    }
}

/// `nts(s, encoding, errors)`: the bytes before the first NUL.
fn nts(s: &[u8]) -> Vec<u8> {
    match s.iter().position(|b| *b == 0) {
        Some(p) => s[..p].to_vec(),
        None => s.to_vec(),
    }
}

/// `str.isspace()` for an ASCII character.
fn unicode_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t'..=b'\r' | 0x1c..=0x1f)
}

/// `Py_ISSPACE`.
fn ascii_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t'..=b'\r')
}

/// The digits of a Python integer literal in `base` (8 or 10) with optional sign, a `0o` prefix
/// for base 8, single underscores between digits, and `space` around it: `Ok(None)` where
/// `int()` raises ValueError, FALLBACK where the value needs more than 128 bits.
fn parse_int(s: &[u8], base: u32, space: fn(u8) -> bool) -> Result<Option<i128>, Error> {
    let mut i = 0;
    while i < s.len() && space(s[i]) {
        i += 1;
    }
    let mut end = s.len();
    while end > i && space(s[end - 1]) {
        end -= 1;
    }
    let s = &s[i..end];
    let mut i = 0;
    let negative = match s.first() {
        Some(b'-') => {
            i += 1;
            true
        }
        Some(b'+') => {
            i += 1;
            false
        }
        _ => false,
    };
    if base == 8 && s.get(i) == Some(&b'0') && matches!(s.get(i + 1), Some(b'o' | b'O')) {
        i += 2;
        if s.get(i) == Some(&b'_') {
            i += 1;
        }
    }
    let digits = &s[i..];
    if digits.is_empty() || digits[0] == b'_' || digits[digits.len() - 1] == b'_' {
        return Ok(None);
    }
    let mut value: Option<i128> = Some(0);
    let mut count = 0usize;
    let mut previous = 0u8;
    for &c in digits {
        if c == b'_' {
            if previous == b'_' {
                return Ok(None);
            }
        } else {
            let d = (c as char).to_digit(base);
            let Some(d) = d else {
                return Ok(None);
            };
            count += 1;
            value = value
                .and_then(|v| v.checked_mul(i128::from(base)))
                .and_then(|v| v.checked_add(i128::from(d)));
        }
        previous = c;
    }
    match value {
        Some(v) => Ok(Some(if negative { -v } else { v })),
        // int() refuses more than 4300 digits.
        None if count > 4300 => Ok(None),
        None => Err(Error::new(FALLBACK, "integer beyond 128 bits")),
    }
}

/// `int(value)` for a pax value decoded to str: ASCII text only; other text may hold Unicode
/// digits or spaces, so it stays with Python.
fn int_text(value: &[u8]) -> Result<Option<i128>, Error> {
    if value.is_ascii() {
        return parse_int(value, 10, unicode_space);
    }
    if std::str::from_utf8(value).is_err() {
        // surrogateescape characters are neither digits nor spaces.
        return Ok(None);
    }
    Err(Error::new(FALLBACK, "pax number outside ASCII"))
}

/// `int(value)` for bytes.
fn int_bytes(value: &[u8]) -> Result<Option<i128>, Error> {
    parse_int(value, 10, ascii_space)
}

fn value_error() -> Tar {
    Tar::Raise(Error::raised("ValueError"))
}

/// `nti(s)`: a number field.
fn nti(s: &[u8]) -> Result<i128, Tar> {
    let Some(&first) = s.first() else {
        return Err(Tar::Raise(Error::raised("IndexError")));
    };
    if first == 0o200 || first == 0o377 {
        let mut n: i128 = 0;
        for &b in &s[1..] {
            n = (n << 8) + i128::from(b);
        }
        if first == 0o377 {
            n -= 1i128 << (8 * (s.len() - 1));
        }
        return Ok(n);
    }
    let text = nts(s);
    if !text.is_ascii() {
        return Err(Tar::Invalid);
    }
    let mut a = 0;
    let mut b = text.len();
    while a < b && unicode_space(text[a]) {
        a += 1;
    }
    while b > a && unicode_space(text[b - 1]) {
        b -= 1;
    }
    let stripped: &[u8] = if a == b { b"0" } else { &text[a..b] };
    match parse_int(stripped, 8, unicode_space) {
        Ok(Some(n)) => Ok(n),
        Ok(None) => Err(Tar::Invalid),
        Err(e) => Err(Tar::Raise(e)),
    }
}

/// `TarInfo._block(count)`.
fn block(count: i128) -> Result<i128, Tar> {
    if count < 0 {
        return Err(Tar::Invalid);
    }
    Ok((count + BLOCKSIZE as i128 - 1) / BLOCKSIZE as i128 * BLOCKSIZE as i128)
}

/// `calc_chksums(buf)`.
fn calc_chksums(buf: &[u8]) -> (i128, i128) {
    let fields = buf[..148].iter().chain(&buf[156..512]);
    let unsigned: i128 = 256 + fields.clone().map(|b| i128::from(*b)).sum::<i128>();
    let signed: i128 = 256 + fields.map(|b| i128::from(*b as i8)).sum::<i128>();
    (unsigned, signed)
}

/// `TarInfo.frombuf(buf, encoding, errors)`.
fn frombuf(buf: &[u8]) -> Result<Member, Tar> {
    if buf.is_empty() {
        return Err(Tar::Empty);
    }
    if buf.len() != BLOCKSIZE {
        return Err(Tar::Truncated);
    }
    if buf.iter().all(|b| *b == 0) {
        return Err(Tar::Eof);
    }
    let chksum = nti(&buf[148..156])?;
    let (unsigned, signed) = calc_chksums(buf);
    if chksum != unsigned && chksum != signed {
        return Err(Tar::Invalid);
    }
    let mut obj = Member {
        name: nts(&buf[0..100]),
        mode: nti(&buf[100..108])?,
        kind: b'0',
        size: 0,
        linkname: Vec::new(),
        offset_data: 0,
        sparse: None,
        sparse_structs: None,
    };
    nti(&buf[108..116])?; // uid
    nti(&buf[116..124])?; // gid
    obj.size = nti(&buf[124..136])?;
    nti(&buf[136..148])?; // mtime
    obj.kind = buf[156];
    obj.linkname = nts(&buf[157..257]);
    nti(&buf[329..337])?; // devmajor
    nti(&buf[337..345])?; // devminor
    let prefix = nts(&buf[345..500]);
    // Old V7 tar format represents a directory as a regular file with a trailing slash.
    if obj.kind == 0 && obj.name.ends_with(b"/") {
        obj.kind = b'5';
    }
    // The old GNU sparse format occupies some of the unused space in the buffer for up to 4
    // sparse structures. Save them for later processing in _proc_sparse().
    if obj.kind == b'S' {
        let mut pos = 386;
        let mut structs = Vec::new();
        for _ in 0..4 {
            let offset = nti(&buf[pos..pos + 12])?;
            let numbytes = nti(&buf[pos + 12..pos + 24])?;
            structs.push((offset, numbytes));
            pos += 24;
        }
        let isextended = buf[482] != 0;
        let origsize = nti(&buf[483..495])?;
        obj.sparse_structs = Some((structs, isextended, origsize));
    }
    if obj.isdir() {
        rstrip_slash(&mut obj.name);
    }
    if !prefix.is_empty() && !GNU_TYPES.contains(&obj.kind) {
        let mut name = prefix;
        name.push(b'/');
        name.extend_from_slice(&obj.name);
        obj.name = name;
    }
    Ok(obj)
}

/// `dict` order and replacement for pax headers keyed by their decoded keyword.
type Headers = Vec<(Vec<u8>, Vec<u8>)>;

fn header<'a>(headers: &'a Headers, key: &[u8]) -> Option<&'a Vec<u8>> {
    headers.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn set_header(headers: &mut Headers, key: Vec<u8>, value: Vec<u8>) {
    match headers.iter_mut().find(|(k, _)| *k == key) {
        Some(slot) => slot.1 = value,
        None => headers.push((key, value)),
    }
}

/// `TarInfo._apply_pax_info`: only the fields a reader of this archive observes.
fn apply_pax_info(obj: &mut Member, headers: &Headers) -> Result<(), Tar> {
    for (keyword, value) in headers {
        match keyword.as_slice() {
            b"GNU.sparse.name" => obj.name = value.clone(),
            b"GNU.sparse.size" | b"GNU.sparse.realsize" => {
                obj.size = int_text(value)?.ok_or_else(value_error)?;
            }
            b"path" => {
                let mut v = value.clone();
                rstrip_slash(&mut v);
                obj.name = v;
            }
            b"linkpath" => obj.linkname = value.clone(),
            b"size" => obj.size = int_text(value)?.unwrap_or(0),
            // mtime, uid, gid, uname and gname: conversion failures become 0 and nothing here
            // reads them.
            _ => {}
        }
    }
    Ok(())
}

/// A tar archive read as a stream (`tarfile.open(fileobj=frame, mode="r|", bufsize=BLOCK)`).
pub struct Archive {
    stream: Stream,
    offset: i128,
    pax_headers: Headers,
    first: Option<Option<Member>>,
    loaded: bool,
}

impl Archive {
    fn open(frame: Frame) -> Result<Self, Tar> {
        let mut archive = Archive {
            stream: Stream {
                frame,
                buf: Vec::new(),
                pos: 0,
                ended: false,
            },
            offset: 0,
            pax_headers: Vec::new(),
            first: None,
            loaded: false,
        };
        let first = archive.advance()?;
        archive.first = Some(first);
        Ok(archive)
    }

    /// `TarFile.offset`: where the next member's header begins.
    pub fn offset(&self) -> i128 {
        self.offset
    }

    /// The next member, as iterating the TarFile yields it; `None` at the end.
    #[allow(clippy::should_implement_trait)]
    pub fn next(&mut self) -> Result<Option<Member>, Error> {
        if let Some(first) = self.first.take() {
            return Ok(first);
        }
        if self.loaded {
            return Ok(None);
        }
        self.advance().map_err(Tar::into_error)
    }

    /// `shutil.copyfileobj(tf.extractfile(member), out)`: `Ok(false)` where `extractfile`
    /// returns None.
    pub fn extract(&mut self, member: &Member, out: &mut dyn Write) -> Result<bool, Error> {
        if !(member.isreg() || !member.supported()) {
            if member.islnk() || member.issym() {
                // "cannot extract (sym)link as file object" (StreamError).
                return Err(invalid());
            }
            return Ok(false);
        }
        if member.sparse.is_some() {
            // Sparse members hold zero runs; restore refuses them before extraction.
            return Err(Error::new(FALLBACK, "sparse member extraction"));
        }
        let mut position: i128 = 0;
        while position < member.size {
            let length = (member.size - position).min(BLOCK as i128);
            self.stream
                .seek(member.offset_data as i128 + position)
                .map_err(Tar::into_error)?;
            let b = self.stream.read(length as u128)?;
            if b.len() as i128 != length {
                // "unexpected end of data" (ReadError).
                return Err(invalid());
            }
            out.write_all(&b).map_err(os)?;
            position += length;
        }
        Ok(true)
    }

    /// `TarFile.next()`.
    fn advance(&mut self) -> Result<Option<Member>, Tar> {
        if self.offset != self.stream.tell() as i128 {
            if self.offset == 0 {
                return Ok(None);
            }
            self.stream.seek(self.offset - 1)?;
            if self.stream.read(1)?.is_empty() {
                return Err(Tar::Read);
            }
        }
        let tarinfo = match self.fromtarfile(0) {
            Ok(m) => Some(m),
            Err(Tar::Eof) => None,
            Err(Tar::Invalid | Tar::Empty | Tar::Truncated) if self.offset == 0 => {
                return Err(Tar::Read);
            }
            Err(Tar::Invalid | Tar::Empty | Tar::Truncated) => None,
            Err(Tar::Subsequent) => return Err(Tar::Read),
            Err(e) => return Err(e),
        };
        if tarinfo.is_none() {
            self.loaded = true;
        }
        Ok(tarinfo)
    }

    /// `TarInfo.fromtarfile(tarfile)`.
    fn fromtarfile(&mut self, depth: usize) -> Result<Member, Tar> {
        if depth > MAX_NESTING {
            return Err(Tar::Raise(Error::new(
                FALLBACK,
                "tar headers nested too deeply",
            )));
        }
        let buf = self.stream.read(BLOCKSIZE as u128)?;
        let obj = frombuf(&buf)?;
        match obj.kind {
            b'L' | b'K' => self.proc_gnulong(obj, depth),
            b'S' => self.proc_sparse(obj),
            b'x' | b'g' | b'X' => self.proc_pax(obj, depth),
            _ => self.proc_builtin(obj),
        }
    }

    fn subsequent(&mut self, depth: usize) -> Result<Member, Tar> {
        match self.fromtarfile(depth + 1) {
            Err(e) if e.is_header() => Err(Tar::Subsequent),
            other => other,
        }
    }

    fn proc_builtin(&mut self, mut obj: Member) -> Result<Member, Tar> {
        obj.offset_data = self.stream.tell();
        let mut offset = obj.offset_data as i128;
        if obj.isreg() || !obj.supported() {
            // Skip the following data blocks.
            offset += block(obj.size)?;
        }
        self.offset = offset;
        // Patch the TarInfo object with saved global header information.
        let headers = self.pax_headers.clone();
        apply_pax_info(&mut obj, &headers)?;
        if obj.isdir() {
            rstrip_slash(&mut obj.name);
        }
        Ok(obj)
    }

    fn proc_gnulong(&mut self, obj: Member, depth: usize) -> Result<Member, Tar> {
        let buf = self.stream.read(block(obj.size)? as u128)?;
        let mut next = self.subsequent(depth)?;
        if obj.kind == b'L' {
            next.name = nts(&buf);
        } else {
            next.linkname = nts(&buf);
        }
        if next.isdir() && next.name.ends_with(b"/") {
            next.name.pop();
        }
        Ok(next)
    }

    fn proc_sparse(&mut self, mut obj: Member) -> Result<Member, Tar> {
        let (mut structs, mut isextended, origsize) = obj.sparse_structs.take().unwrap_or_default();
        while isextended {
            let buf = self.stream.read(BLOCKSIZE as u128)?;
            let mut pos = 0;
            let slice = |a: usize, b: usize| &buf[a.min(buf.len())..b.min(buf.len())];
            for _ in 0..21 {
                let offset = nti(slice(pos, pos + 12))?;
                let numbytes = nti(slice(pos + 12, pos + 24))?;
                if offset != 0 && numbytes != 0 {
                    structs.push((offset, numbytes));
                }
                pos += 24;
            }
            isextended = *buf
                .get(504)
                .ok_or(Tar::Raise(Error::raised("IndexError")))?
                != 0;
        }
        obj.sparse = Some(structs);
        obj.offset_data = self.stream.tell();
        self.offset = obj.offset_data as i128 + block(obj.size)?;
        obj.size = origsize;
        Ok(obj)
    }

    fn proc_pax(&mut self, obj: Member, depth: usize) -> Result<Member, Tar> {
        let buf = self.stream.read(block(obj.size)? as u128)?;
        let global = obj.kind == b'g';
        let mut headers = if global {
            std::mem::take(&mut self.pax_headers)
        } else {
            self.pax_headers.clone()
        };
        let parsed = parse_pax(&buf);
        let raw = match parsed {
            Ok(raw) => raw,
            Err(e) => {
                if global {
                    self.pax_headers = headers;
                }
                return Err(e);
            }
        };
        for (keyword, value) in &raw {
            set_header(&mut headers, keyword.clone(), value.clone());
        }
        if global {
            self.pax_headers = headers.clone();
        }
        let mut next = self.subsequent(depth)?;
        if header(&headers, b"GNU.sparse.map").is_some() {
            // GNU extended sparse format version 0.1.
            let map = header(&headers, b"GNU.sparse.map")
                .cloned()
                .unwrap_or_default();
            let mut numbers = Vec::new();
            for x in map.split(|b| *b == b',') {
                numbers.push(int_text(x)?.ok_or_else(value_error)?);
            }
            next.sparse = Some(
                numbers
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .map(|p| (p[0], p[1]))
                    .collect(),
            );
        } else if header(&headers, b"GNU.sparse.size").is_some() {
            // GNU extended sparse format version 0.0.
            let (mut offsets, mut numbytes) = (Vec::new(), Vec::new());
            for (keyword, value) in &raw {
                let list = match keyword.as_slice() {
                    b"GNU.sparse.offset" => &mut offsets,
                    b"GNU.sparse.numbytes" => &mut numbytes,
                    _ => continue,
                };
                if std::str::from_utf8(value).is_err() {
                    return Err(Tar::Invalid);
                }
                list.push(int_text(value)?.ok_or(Tar::Invalid)?);
            }
            next.sparse = Some(offsets.into_iter().zip(numbytes).collect());
        } else if header(&headers, b"GNU.sparse.major").map(Vec::as_slice) == Some(b"1")
            && header(&headers, b"GNU.sparse.minor").map(Vec::as_slice) == Some(b"0")
        {
            // GNU extended sparse format version 1.0.
            self.proc_gnusparse_10(&mut next)?;
        }
        if obj.kind == b'x' || obj.kind == b'X' {
            apply_pax_info(&mut next, &headers)?;
            if header(&headers, b"size").is_some() {
                let mut offset = next.offset_data as i128;
                if next.isreg() || !next.supported() {
                    offset += block(next.size)?;
                }
                self.offset = offset;
            }
        }
        Ok(next)
    }

    fn proc_gnusparse_10(&mut self, next: &mut Member) -> Result<(), Tar> {
        fn split(buf: &[u8]) -> Result<(Vec<u8>, Vec<u8>), Tar> {
            let i = buf
                .iter()
                .position(|b| *b == b'\n')
                .ok_or_else(value_error)?;
            Ok((buf[..i].to_vec(), buf[i + 1..].to_vec()))
        }
        let buf = self.stream.read(BLOCKSIZE as u128)?;
        let (fields, mut buf) = split(&buf)?;
        let fields = int_bytes(&fields)?.ok_or_else(value_error)?;
        let mut sparse: Vec<i128> = Vec::new();
        while (sparse.len() as i128) < fields.saturating_mul(2) {
            if !buf.contains(&b'\n') {
                let more = self.stream.read(BLOCKSIZE as u128)?;
                buf.extend_from_slice(&more);
            }
            let (number, rest) = split(&buf)?;
            buf = rest;
            sparse.push(int_bytes(&number)?.ok_or_else(value_error)?);
        }
        next.offset_data = self.stream.tell();
        next.sparse = Some(
            sparse
                .as_chunks::<2>()
                .0
                .iter()
                .map(|p| (p[0], p[1]))
                .collect(),
        );
        Ok(())
    }
}

/// The records of a pax header: (length, keyword, value), or InvalidHeaderError.
fn parse_pax(buf: &[u8]) -> Result<Headers, Tar> {
    let mut pos = 0usize;
    let mut raw = Vec::new();
    while buf.len() > pos && buf[pos] != 0 {
        // `([0-9]{1,20}) ` matched at pos.
        let digits = buf[pos..].iter().take_while(|b| b.is_ascii_digit()).count();
        if digits == 0 || digits > 20 || buf.get(pos + digits) != Some(&b' ') {
            return Err(Tar::Invalid);
        }
        let length: u128 = std::str::from_utf8(&buf[pos..pos + digits])
            .ok()
            .and_then(|d| d.parse().ok())
            .ok_or(Tar::Invalid)?;
        // Headers must be at least 5 bytes, shortest being '5 x=\n'. Value is allowed to be
        // empty.
        if length < 5 || pos as u128 + length > buf.len() as u128 {
            return Err(Tar::Invalid);
        }
        let length = length as usize;
        let end = pos + length - 1;
        let start = pos + digits + 1;
        let record = if start <= end {
            &buf[start..end]
        } else {
            &[][..]
        };
        let (keyword, equals, value) = match record.iter().position(|b| *b == b'=') {
            Some(i) => (&record[..i], true, &record[i + 1..]),
            None => (record, false, &[][..]),
        };
        if keyword.is_empty() || !equals || buf[end] != b'\n' {
            return Err(Tar::Invalid);
        }
        raw.push((keyword.to_vec(), value.to_vec()));
        pos += length;
    }
    Ok(raw)
}

/// Validate exactly one compressed tar before opening the writer fence: `body` reads the
/// archive, then the rest of the stream must be the archive's end and padding.
pub fn contents<T>(
    path: &Path,
    body: impl FnOnce(&mut Archive) -> Result<T, Error>,
) -> Result<T, Error> {
    let mut data = File::open(crate::py::path_arg(&path.to_string_lossy())?).map_err(os)?;
    let header = read_once(&mut data, 5)?;
    data.seek(SeekFrom::Start(0)).map_err(os)?;
    let chunks = if header.len() >= 4 && header[..4] == MAGIC {
        // Content checksum required.
        require(
            header.len() == 5 && header[4] & 4 != 0,
            "INVALID_BACKUP",
            "",
        )?;
        Chunks::Compact(data, Zstd::new()?)
    } else {
        Chunks::Legacy(data, Inflater::new()?)
    };
    let (frsize, bavail) = super::backup_storage::statvfs(&super::backup_storage::parent_of(path))?;
    let frame = Frame {
        chunks,
        limit: u128::from(frsize) * u128::from(bavail),
        total: 0,
        last: 0,
    };
    let mut archive = Archive::open(frame).map_err(Tar::into_error)?;
    let value = body(&mut archive)?;
    let end = archive.offset;
    archive.stream.frame.finish(end)?;
    Ok(value)
}
