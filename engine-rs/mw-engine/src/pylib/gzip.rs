//! The write path of Python's `gzip.GzipFile` (CPython 3.14) as `ops.seal_snapshot` uses it:
//! `GzipFile(fileobj=stream, mode="wb", compresslevel=level)` with no file name and the default
//! `mtime=None` (`int(time.time())`), over the system zlib that Python's `zlib` module links
//! (`/usr/lib/libz` on macOS, the distribution's libz elsewhere): the same 10-byte header (no
//! FNAME, XFL 4 for level 1, 2 for level 9, OS 255), the raw deflate stream of
//! `zlib.compressobj(level, DEFLATED, -MAX_WBITS, DEF_MEM_LEVEL, 0)`, and the CRC-32 and size
//! trailer. Deflate output does not depend on how the input is split into calls (zlib only emits
//! once its lookahead is full or on a flush), so `write` compresses each call directly.

use std::io::{self, Write};
use std::os::raw::{c_char, c_int, c_uint, c_ulong, c_void};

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

/// `io.DEFAULT_BUFFER_SIZE` in Python 3.14: the buffer of a Popen pipe opened with `bufsize=-1`.
pub const DEFAULT_BUFFER_SIZE: usize = 128 * 1024;

const Z_OK: c_int = 0;
const Z_STREAM_END: c_int = 1;
const Z_BUF_ERROR: c_int = -5;
const Z_NO_FLUSH: c_int = 0;
const Z_FINISH: c_int = 4;
const Z_DEFLATED: c_int = 8;
const MAX_WBITS: c_int = 15;
const DEF_MEM_LEVEL: c_int = 8;

#[link(name = "z")]
unsafe extern "C" {
    fn zlibVersion() -> *const c_char;
    fn deflateInit2_(
        strm: *mut ZStream,
        level: c_int,
        method: c_int,
        window_bits: c_int,
        mem_level: c_int,
        strategy: c_int,
        version: *const c_char,
        stream_size: c_int,
    ) -> c_int;
    fn deflate(strm: *mut ZStream, flush: c_int) -> c_int;
    fn deflateEnd(strm: *mut ZStream) -> c_int;
    fn crc32(crc: c_ulong, buf: *const u8, len: c_uint) -> c_ulong;
}

/// `zlib.crc32(data, value)`.
pub fn crc(value: u32, data: &[u8]) -> u32 {
    let mut crc_value = c_ulong::from(value);
    // zlib takes at most `c_uint` bytes per call; Python's binding splits the same way.
    for chunk in data.chunks(c_uint::MAX as usize) {
        // SAFETY: the pointer and length describe a live slice.
        #[allow(unsafe_code)]
        unsafe {
            crc_value = crc32(crc_value, chunk.as_ptr(), chunk.len() as c_uint);
        }
    }
    crc_value as u32
}

fn zerror(what: &str, rc: c_int) -> io::Error {
    // Python raises `zlib.error`; nothing in the engine catches it by type.
    io::Error::other(format!("zlib {what} failed ({rc})"))
}

/// A raw deflate stream, as Python's `zlib.Compress`.
struct Deflate {
    z: Box<ZStream>,
}

impl Deflate {
    fn new(level: c_int) -> io::Result<Self> {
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
        // SAFETY: a zeroed stream with null allocators, as deflateInit2 expects.
        #[allow(unsafe_code)]
        let rc = unsafe {
            deflateInit2_(
                &mut *z,
                level,
                Z_DEFLATED,
                -MAX_WBITS,
                DEF_MEM_LEVEL,
                0,
                zlibVersion(),
                std::mem::size_of::<ZStream>() as c_int,
            )
        };
        if rc != Z_OK {
            return Err(zerror("deflateInit2", rc));
        }
        Ok(Deflate { z })
    }

    /// `compress(data)` (`Z_NO_FLUSH`) or `flush()` (`Z_FINISH`): all output so far.
    fn run(&mut self, data: &[u8], flush: c_int) -> io::Result<Vec<u8>> {
        let mut out = Vec::new();
        let mut rest = data;
        loop {
            let take = rest.len().min(c_uint::MAX as usize);
            self.z.next_in = rest.as_ptr();
            self.z.avail_in = take as c_uint;
            let last = take == rest.len();
            let mode = if last { flush } else { Z_NO_FLUSH };
            loop {
                let mut block = vec![0u8; 64 << 10];
                self.z.next_out = block.as_mut_ptr();
                self.z.avail_out = block.len() as c_uint;
                // SAFETY: input and output pointers describe live buffers for this call.
                #[allow(unsafe_code)]
                let rc = unsafe { deflate(&mut *self.z, mode) };
                let produced = block.len() - self.z.avail_out as usize;
                block.truncate(produced);
                out.extend_from_slice(&block);
                match rc {
                    Z_STREAM_END => break,
                    Z_OK | Z_BUF_ERROR => {
                        if self.z.avail_out != 0 {
                            break;
                        }
                    }
                    rc => return Err(zerror("deflate", rc)),
                }
            }
            rest = &rest[take..];
            self.z.next_in = std::ptr::null();
            self.z.avail_in = 0;
            if last {
                return Ok(out);
            }
        }
    }
}

impl Drop for Deflate {
    fn drop(&mut self) {
        // SAFETY: the stream was initialized by deflateInit2 and is ended once.
        #[allow(unsafe_code)]
        unsafe {
            deflateEnd(&mut *self.z);
        }
    }
}

/// `gzip.GzipFile(fileobj=out, mode="wb", compresslevel=level)` with an `mtime` of
/// `int(time.time())`, which the caller reads. Call `close` to write the trailer.
pub struct GzipWriter<'a> {
    out: &'a mut dyn Write,
    deflate: Deflate,
    crc: u32,
    size: u64,
}

impl<'a> GzipWriter<'a> {
    pub fn new(out: &'a mut dyn Write, level: i32, mtime: i64) -> io::Result<Self> {
        // Each piece of the header is its own `fileobj.write`, as `_write_gzip_header` does.
        out.write_all(b"\x1f\x8b")?;
        out.write_all(b"\x08")?;
        out.write_all(&[0])?;
        // `write32u(fileobj, int(mtime))`: struct.pack("<L") refuses values outside 32 bits.
        let mtime = u32::try_from(mtime).map_err(|_| io::Error::other("struct.error"))?;
        out.write_all(&mtime.to_le_bytes())?;
        out.write_all(match level {
            9 => b"\x02",
            1 => b"\x04",
            _ => b"\x00",
        })?;
        out.write_all(b"\xff")?;
        Ok(GzipWriter {
            out,
            deflate: Deflate::new(level)?,
            crc: 0,
            size: 0,
        })
    }

    /// `close()`: the rest of the deflate stream, then CRC-32 and size modulo 2**32.
    pub fn close(mut self) -> io::Result<()> {
        let tail = self.deflate.run(&[], Z_FINISH)?;
        self.out.write_all(&tail)?;
        self.out.write_all(&self.crc.to_le_bytes())?;
        self.out
            .write_all(&((self.size & 0xffff_ffff) as u32).to_le_bytes())?;
        Ok(())
    }
}

impl Write for GzipWriter<'_> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        if !data.is_empty() {
            let compressed = self.deflate.run(data, Z_NO_FLUSH)?;
            self.out.write_all(&compressed)?;
            self.size += data.len() as u64;
            self.crc = crc(self.crc, data);
        }
        Ok(data.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::{Command, Stdio};

    /// Python's own `GzipFile` over the same bytes, with the same mtime.
    fn python(data: &[u8], level: i32, mtime: i64) -> Vec<u8> {
        let code = format!(
            "import gzip, io, sys\nclass S:\n    def __init__(self): self.b = io.BytesIO()\n    def write(self, d): return self.b.write(d)\ns = S()\nimport time\ntime.time = lambda: {mtime}.75\nwith gzip.GzipFile(fileobj=s, mode='wb', compresslevel={level}) as g:\n    data = sys.stdin.buffer.read()\n    for i in range(0, len(data), 262144):\n        g.write(data[i:i + 262144])\nsys.stdout.buffer.write(s.b.getvalue())\n"
        );
        let mut child = Command::new("python3")
            .args(["-I", "-c", &code])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("python3");
        let mut stdin = child.stdin.take().unwrap();
        let input = data.to_vec();
        let writer = std::thread::spawn(move || stdin.write_all(&input));
        let out = child.wait_with_output().unwrap();
        writer.join().unwrap().unwrap();
        assert!(out.status.success());
        out.stdout
    }

    #[test]
    fn matches_python_gzipfile() {
        let mut data = Vec::new();
        let mut x: u64 = 7;
        for i in 0..400_000u32 {
            x = x
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            if i % 3 == 0 {
                data.extend_from_slice(b"tar header block ");
            }
            data.push((x >> 59) as u8 + b'a');
        }
        data.extend(std::iter::repeat_n(0u8, 300_000));
        for (level, chunk) in [(1, 7usize), (1, 262_144), (6, 100_000), (9, 1 << 20)] {
            let mut out = Vec::new();
            let mut g = GzipWriter::new(&mut out, level, 1_767_000_000).unwrap();
            for part in data.chunks(chunk) {
                g.write_all(part).unwrap();
            }
            g.close().unwrap();
            assert_eq!(out, python(&data, level, 1_767_000_000), "level {level}");
        }
        let mut empty = Vec::new();
        GzipWriter::new(&mut empty, 1, 5).unwrap().close().unwrap();
        assert_eq!(empty, python(b"", 1, 5));
    }
}
