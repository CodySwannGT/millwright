//! The write path of Python's `tarfile` (CPython 3.14) as `ops.backup` uses it:
//! `tarfile.open(fileobj=stream, mode="w")` (PAX format, UTF-8 with `surrogateescape`, no
//! dereferencing), `TarFile.add(name, arcname, recursive)` (`gettarinfo` from `os.lstat`, hard links
//! to an already archived inode become `LNKTYPE` members, `pwd`/`grp` names), `addfile` (16 KiB
//! copy blocks, "unexpected end of data" on a short file) and `close` (two zero blocks, then
//! padding to 20 blocks).
//!
//! Every member gets a pax header, because `st_mtime` is a float: `mtime=<repr(float)>`, plus
//! `path`, `linkpath`, `uname` and `gname` for non-ASCII or long values and the numbers that
//! overflow their ustar fields, in Python's order, with `hdrcharset=BINARY` first when a value is
//! not UTF-8. The ustar fields hold the ASCII form of each string (one `?` per code point that is
//! not ASCII, cut to the field), `round(st_mtime)` and the mode's low 12 bits.
//!
//! Names are bytes, as Python's `surrogateescape` names encode back to the file system's bytes.

use crate::py::os_error;
use mw_store::Error;
use std::collections::HashMap;
use std::ffi::CStr;
use std::fs::File;
use std::io::Read;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

pub const BLOCKSIZE: u128 = 512;
pub const RECORDSIZE: u128 = BLOCKSIZE * 20;
const COPY: usize = 16 * 1024;

pub const REGTYPE: u8 = b'0';
pub const LNKTYPE: u8 = b'1';
pub const SYMTYPE: u8 = b'2';
pub const CHRTYPE: u8 = b'3';
pub const BLKTYPE: u8 = b'4';
pub const DIRTYPE: u8 = b'5';
pub const FIFOTYPE: u8 = b'6';
const XHDTYPE: u8 = b'x';

/// A member written so far (`TarFile.members`): its name, size and type.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Added {
    pub name: Vec<u8>,
    pub size: u64,
    pub kind: u8,
}

impl Added {
    /// `TarInfo.isfile()`.
    pub fn isfile(&self) -> bool {
        self.kind == REGTYPE
    }
}

/// The code points of a `surrogateescape` name: each valid UTF-8 character, and each byte that is
/// not part of one (which Python holds as a lone surrogate).
fn code_points(bytes: &[u8]) -> Vec<Option<char>> {
    let mut out = Vec::new();
    for chunk in bytes.utf8_chunks() {
        out.extend(chunk.valid().chars().map(Some));
        out.extend(chunk.invalid().iter().map(|_| None));
    }
    out
}

/// `stn(s, length, "ascii", "replace")`.
fn stn_ascii(s: &[u8], length: usize) -> Vec<u8> {
    let mut b: Vec<u8> = code_points(s)
        .into_iter()
        .map(|c| match c {
            Some(c) if c.is_ascii() => c as u8,
            _ => b'?',
        })
        .collect();
    b.resize(length, 0);
    b.truncate(length);
    b
}

/// `itn(n, digits, USTAR_FORMAT)`: octal digits and a NUL; ValueError beyond the field.
fn itn(n: u128, digits: u32) -> Result<Vec<u8>, Error> {
    if n >= 8u128.pow(digits - 1) {
        return Err(Error::raised("ValueError"));
    }
    let mut s = format!("{n:0width$o}", width = (digits - 1) as usize).into_bytes();
    s.push(0);
    Ok(s)
}

/// The fields `_create_header` writes.
struct Info<'a> {
    name: &'a [u8],
    mode: u32,
    uid: u128,
    gid: u128,
    size: u128,
    mtime: u128,
    kind: u8,
    linkname: &'a [u8],
    uname: &'a [u8],
    gname: &'a [u8],
    device: Option<(u128, u128)>,
}

/// `TarInfo._create_header(info, USTAR_FORMAT, "ascii", "replace")` with `POSIX_MAGIC`.
fn create_header(info: &Info) -> Result<Vec<u8>, Error> {
    let (devmajor, devminor) = match info.device {
        Some((major, minor)) => (itn(major, 8)?, itn(minor, 8)?),
        None => (vec![0; 8], vec![0; 8]),
    };
    let mut buf = Vec::with_capacity(512);
    buf.extend(stn_ascii(info.name, 100));
    buf.extend(itn(u128::from(info.mode & 0o7777), 8)?);
    buf.extend(itn(info.uid, 8)?);
    buf.extend(itn(info.gid, 8)?);
    buf.extend(itn(info.size, 12)?);
    buf.extend(itn(info.mtime, 12)?);
    buf.extend(b"        ");
    buf.push(info.kind);
    buf.extend(stn_ascii(info.linkname, 100));
    buf.extend(b"ustar\x0000");
    buf.extend(stn_ascii(info.uname, 32));
    buf.extend(stn_ascii(info.gname, 32));
    buf.extend(devmajor);
    buf.extend(devminor);
    buf.extend([0u8; 155]);
    buf.resize(512, 0);
    let chksum: u32 = buf.iter().map(|b| u32::from(*b)).sum();
    buf[148..155].copy_from_slice(format!("{chksum:06o}\0").as_bytes());
    Ok(buf)
}

/// `TarInfo._create_pax_generic_header(pax_headers, XHDTYPE, "utf-8")`.
fn pax_generic_header(records: &[(&str, Vec<u8>)]) -> Result<Vec<u8>, Error> {
    let binary = records.iter().any(|(_, v)| std::str::from_utf8(v).is_err());
    let mut payload = Vec::new();
    if binary {
        payload.extend(b"21 hdrcharset=BINARY\n");
    }
    for (keyword, value) in records {
        let l = keyword.len() + value.len() + 3;
        let mut p = 0usize;
        loop {
            let n = l + p.to_string().len();
            if n == p {
                break;
            }
            p = n;
        }
        payload.extend(p.to_string().into_bytes());
        payload.push(b' ');
        payload.extend(keyword.as_bytes());
        payload.push(b'=');
        payload.extend(value);
        payload.push(b'\n');
    }
    let mut out = create_header(&Info {
        name: b"././@PaxHeader",
        mode: 0,
        uid: 0,
        gid: 0,
        size: payload.len() as u128,
        mtime: 0,
        kind: XHDTYPE,
        linkname: b"",
        uname: b"",
        gname: b"",
        device: None,
    })?;
    let padded = payload.len().div_ceil(512) * 512;
    payload.resize(padded, 0);
    out.extend(payload);
    Ok(out)
}

/// The file facts `gettarinfo` reads from `os.lstat`.
#[derive(Debug, Clone)]
pub struct Stat {
    pub mode: u32,
    pub uid: u32,
    pub gid: u32,
    pub size: u64,
    pub mtime: i64,
    pub mtime_nsec: i64,
    pub ino: u64,
    pub dev: u64,
    pub nlink: u64,
    pub rdev: u64,
}

impl Stat {
    pub fn of(path: &Path) -> Result<Stat, Error> {
        let m = std::fs::symlink_metadata(path).map_err(|e| os_error(&e))?;
        Ok(Stat {
            mode: m.mode(),
            uid: m.uid(),
            gid: m.gid(),
            size: m.size(),
            mtime: m.mtime(),
            mtime_nsec: m.mtime_nsec(),
            ino: m.ino(),
            dev: m.dev(),
            nlink: m.nlink(),
            rdev: m.rdev(),
        })
    }

    /// `st_mtime`: `(double)sec + (double)nsec * 1e-9`, as posixmodule's `fill_time` builds it.
    pub fn st_mtime(&self) -> f64 {
        self.mtime as f64 + self.mtime_nsec as f64 * 1e-9
    }
}

/// `pwd.getpwuid(uid)[0]`, `None` for KeyError.
fn user_name(uid: u32) -> Option<Vec<u8>> {
    let mut buf = vec![0 as libc::c_char; 16384];
    let mut pwd: libc::passwd = unsafe_zeroed_passwd();
    let mut result: *mut libc::passwd = std::ptr::null_mut();
    // SAFETY: the buffers outlive the call; `result` is only read when it points into `pwd`.
    #[allow(unsafe_code)]
    unsafe {
        let rc = libc::getpwuid_r(uid, &mut pwd, buf.as_mut_ptr(), buf.len(), &mut result);
        if rc != 0 || result.is_null() || pwd.pw_name.is_null() {
            return None;
        }
        Some(CStr::from_ptr(pwd.pw_name).to_bytes().to_vec())
    }
}

/// `grp.getgrgid(gid)[0]`, `None` for KeyError.
fn group_name(gid: u32) -> Option<Vec<u8>> {
    let mut buf = vec![0 as libc::c_char; 65536];
    let mut grp: libc::group = unsafe_zeroed_group();
    let mut result: *mut libc::group = std::ptr::null_mut();
    // SAFETY: the buffers outlive the call; `result` is only read when it points into `grp`.
    #[allow(unsafe_code)]
    unsafe {
        let rc = libc::getgrgid_r(gid, &mut grp, buf.as_mut_ptr(), buf.len(), &mut result);
        if rc != 0 || result.is_null() || grp.gr_name.is_null() {
            return None;
        }
        Some(CStr::from_ptr(grp.gr_name).to_bytes().to_vec())
    }
}

fn unsafe_zeroed_passwd() -> libc::passwd {
    // SAFETY: `passwd` is plain C data; all-zero is a valid (empty) value.
    #[allow(unsafe_code)]
    unsafe {
        std::mem::zeroed()
    }
}

fn unsafe_zeroed_group() -> libc::group {
    // SAFETY: `group` is plain C data; all-zero is a valid (empty) value.
    #[allow(unsafe_code)]
    unsafe {
        std::mem::zeroed()
    }
}

/// `round(x)` of a float to an int: ties to even. Python raises for NaN and infinities, which
/// `st_mtime` never is.
fn round_half_even(x: f64) -> i128 {
    x.round_ties_even() as i128
}

/// A `TarFile` open for writing (`mode="w"`) on a stream whose `tell()` was 0.
pub struct TarWriter<'a> {
    out: &'a mut dyn FnMut(&[u8]) -> Result<(), Error>,
    pub offset: u128,
    inodes: HashMap<(u64, u64), Vec<u8>>,
    unames: HashMap<u32, Vec<u8>>,
    gnames: HashMap<u32, Vec<u8>>,
    pub members: Vec<Added>,
    closed: bool,
}

impl<'a> TarWriter<'a> {
    pub fn new(out: &'a mut dyn FnMut(&[u8]) -> Result<(), Error>) -> Self {
        TarWriter {
            out,
            offset: 0,
            inodes: HashMap::new(),
            unames: HashMap::new(),
            gnames: HashMap::new(),
            members: Vec::new(),
            closed: false,
        }
    }

    /// `TarFile.add(name, arcname, recursive)` without a filter.
    pub fn add(&mut self, name: &Path, arcname: &[u8], recursive: bool) -> Result<(), Error> {
        // `os.path.splitdrive` is a no-op on POSIX; then `arcname.lstrip("/")`.
        let start = arcname
            .iter()
            .position(|b| *b != b'/')
            .unwrap_or(arcname.len());
        let arcname = arcname[start..].to_vec();
        let st = Stat::of(name)?;
        let fmt = st.mode & crate::pylib::modes::S_IFMT;
        let mut linkname: Vec<u8> = Vec::new();
        let kind = if fmt == crate::pylib::modes::S_IFREG {
            let inode = (st.ino, st.dev);
            match self.inodes.get(&inode) {
                Some(first) if st.nlink > 1 && *first != arcname => {
                    linkname = first.clone();
                    LNKTYPE
                }
                _ => {
                    if inode.0 != 0 {
                        self.inodes.insert(inode, arcname.clone());
                    }
                    REGTYPE
                }
            }
        } else if fmt == crate::pylib::modes::S_IFDIR {
            DIRTYPE
        } else if fmt == crate::pylib::modes::S_IFIFO {
            FIFOTYPE
        } else if fmt == crate::pylib::modes::S_IFLNK {
            linkname = std::fs::read_link(name)
                .map_err(|e| os_error(&e))?
                .as_os_str()
                .as_bytes()
                .to_vec();
            SYMTYPE
        } else if fmt == crate::pylib::modes::S_IFCHR {
            CHRTYPE
        } else if fmt == crate::pylib::modes::S_IFBLK {
            BLKTYPE
        } else {
            // A socket or another unsupported type: skipped silently.
            return Ok(());
        };
        let uname = match self.unames.get(&st.uid) {
            Some(u) => u.clone(),
            None => {
                let u = user_name(st.uid).unwrap_or_default();
                self.unames.insert(st.uid, u.clone());
                u
            }
        };
        let gname = match self.gnames.get(&st.gid) {
            Some(g) => g.clone(),
            None => {
                let g = group_name(st.gid).unwrap_or_default();
                self.gnames.insert(st.gid, g.clone());
                g
            }
        };
        let size = if kind == REGTYPE { st.size } else { 0 };
        let device = if kind == CHRTYPE || kind == BLKTYPE {
            let rdev = st.rdev as libc::dev_t;
            Some((
                libc::major(rdev) as u32 as u128,
                libc::minor(rdev) as u32 as u128,
            ))
        } else {
            None
        };
        let mut member_name = arcname.clone();
        if kind == DIRTYPE && !member_name.ends_with(b"/") {
            member_name.push(b'/');
        }
        let buf = self.header(
            &member_name,
            &st,
            size,
            kind,
            &linkname,
            &uname,
            &gname,
            device,
        )?;
        if kind == REGTYPE {
            // `bltn_open(name, "rb")`, which follows a link swapped in after `lstat`.
            let mut f = File::open(name).map_err(|e| os_error(&e))?;
            self.write(&buf)?;
            self.copy(&mut f, size)?;
        } else {
            self.write(&buf)?;
        }
        self.members.push(Added {
            name: member_name,
            size,
            kind,
        });
        if kind == DIRTYPE && recursive {
            let mut names: Vec<Vec<u8>> = std::fs::read_dir(name)
                .map_err(|e| os_error(&e))?
                .map(|e| {
                    e.map(|e| e.file_name().as_bytes().to_vec())
                        .map_err(|e| os_error(&e))
                })
                .collect::<Result<_, _>>()?;
            names.sort();
            for child in names {
                let mut sub = arcname.clone();
                if !sub.is_empty() && !sub.ends_with(b"/") {
                    sub.push(b'/');
                }
                sub.extend(&child);
                self.add(
                    &name.join(std::ffi::OsStr::from_bytes(&child)),
                    &sub,
                    recursive,
                )?;
            }
        }
        Ok(())
    }

    fn write(&mut self, data: &[u8]) -> Result<(), Error> {
        (self.out)(data)
    }

    /// `tarinfo.tobuf(PAX_FORMAT, "utf-8", "surrogateescape")`: pax records, then the ustar block.
    #[allow(clippy::too_many_arguments)]
    fn header(
        &mut self,
        name: &[u8],
        st: &Stat,
        size: u64,
        kind: u8,
        linkname: &[u8],
        uname: &[u8],
        gname: &[u8],
        device: Option<(u128, u128)>,
    ) -> Result<Vec<u8>, Error> {
        let mut records: Vec<(&str, Vec<u8>)> = Vec::new();
        for (hname, value, length) in [
            ("path", name, 100usize),
            ("linkpath", linkname, 100),
            ("uname", uname, 32),
            ("gname", gname, 32),
        ] {
            // Non-ASCII (`encode("ascii", "strict")` fails), or more code points than the field.
            if !value.is_ascii() || value.len() > length {
                records.push((hname, value.to_vec()));
            }
        }
        let mut fields = [
            u128::from(st.uid),
            u128::from(st.gid),
            u128::from(size),
            0u128,
        ];
        for (i, (field, digits)) in [("uid", 8u32), ("gid", 8), ("size", 12)]
            .into_iter()
            .enumerate()
        {
            if fields[i] >= 8u128.pow(digits - 1) {
                records.push((field, fields[i].to_string().into_bytes()));
                fields[i] = 0;
            }
        }
        // st_mtime is a float: the rounded value goes in the ustar field, the full value in pax.
        let mtime = st.st_mtime();
        let rounded = round_half_even(mtime);
        fields[3] = if (0..8i128.pow(11)).contains(&rounded) {
            rounded as u128
        } else {
            0
        };
        records.push(("mtime", mw_core::python_float(mtime).into_bytes()));
        let mut out = pax_generic_header(&records)?;
        out.extend(create_header(&Info {
            name,
            mode: st.mode,
            uid: fields[0],
            gid: fields[1],
            size: fields[2],
            mtime: fields[3],
            kind,
            linkname,
            uname,
            gname,
            device,
        })?);
        self.offset += out.len() as u128;
        Ok(out)
    }

    /// `copyfileobj(fileobj, self.fileobj, size, bufsize=None)` and the block padding.
    fn copy(&mut self, f: &mut File, size: u64) -> Result<(), Error> {
        let size = size as usize;
        let (blocks, remainder) = (size / COPY, size % COPY);
        let mut buf = vec![0u8; COPY];
        for n in std::iter::repeat_n(COPY, blocks).chain((remainder > 0).then_some(remainder)) {
            let got = read_full(f, &mut buf[..n])?;
            if got < n {
                // `raise OSError("unexpected end of data")`.
                return Err(Error::raised("OSError"));
            }
            self.write(&buf[..n])?;
        }
        let (mut blocks, remainder) = (size as u128 / BLOCKSIZE, size as u128 % BLOCKSIZE);
        if remainder > 0 {
            self.write(&vec![0u8; (BLOCKSIZE - remainder) as usize])?;
            blocks += 1;
        }
        self.offset += blocks * BLOCKSIZE;
        Ok(())
    }

    /// `TarFile.close()`: two zero blocks, then zero blocks up to a whole record.
    pub fn close(&mut self) -> Result<(), Error> {
        if self.closed {
            return Ok(());
        }
        self.closed = true;
        self.write(&[0u8; 1024])?;
        self.offset += BLOCKSIZE * 2;
        let remainder = self.offset % RECORDSIZE;
        if remainder > 0 {
            self.write(&vec![0u8; (RECORDSIZE - remainder) as usize])?;
        }
        Ok(())
    }
}

/// `BufferedReader.read(n)`: up to `n` bytes, fewer only at the end of the file.
fn read_full(f: &mut File, buf: &mut [u8]) -> Result<usize, Error> {
    let mut got = 0;
    while got < buf.len() {
        match f.read(&mut buf[got..]) {
            Ok(0) => break,
            Ok(k) => got += k,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(os_error(&e)),
        }
    }
    Ok(got)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use std::process::Command;

    /// Python's `tarfile` over the same files, as `ops.backup` adds them.
    fn python(dir: &Path, names: &[&str]) -> Vec<u8> {
        let code = "import io, sys, tarfile\nfrom pathlib import Path\nclass S:\n    def __init__(self): self.b = io.BytesIO()\n    def tell(self): return self.b.tell()\n    def write(self, d): return self.b.write(d)\ns = S()\nroot = Path(sys.argv[1])\nwith tarfile.open(fileobj=s, mode='w') as tf:\n    for n in sys.argv[2:]:\n        tf.add(root / n, n, recursive=False)\nsys.stdout.buffer.write(s.b.getvalue())\n";
        let out = Command::new("python3")
            .args(["-I", "-c", code])
            .arg(dir)
            .args(names)
            .output()
            .expect("python3");
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        out.stdout
    }

    #[test]
    fn matches_python_tarfile() {
        let dir = std::env::temp_dir().join(format!("mw-tarwrite-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("a/b")).unwrap();
        std::fs::write(dir.join("a/one.txt"), b"one").unwrap();
        std::fs::write(dir.join("a/b/big.bin"), vec![7u8; 40_000]).unwrap();
        std::fs::write(dir.join("a/b/empty"), b"").unwrap();
        let long = "n".repeat(120);
        std::fs::write(dir.join(&long), b"long name").unwrap();
        std::fs::write(dir.join("caf\u{e9}.txt"), b"accent").unwrap();
        std::fs::hard_link(dir.join("a/one.txt"), dir.join("a/link.txt")).unwrap();
        std::fs::set_permissions(
            dir.join("a/one.txt"),
            std::fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        std::os::unix::fs::symlink("a/one.txt", dir.join("sym")).unwrap();
        let names = [
            "a/one.txt",
            "a/b/big.bin",
            "a/b/empty",
            long.as_str(),
            "caf\u{e9}.txt",
            "a/link.txt",
            "sym",
            "a/b",
        ];
        let mut got = Vec::new();
        let mut sink = |d: &[u8]| -> Result<(), Error> {
            got.extend_from_slice(d);
            Ok(())
        };
        let mut tf = TarWriter::new(&mut sink);
        for n in names {
            tf.add(&dir.join(n), n.as_bytes(), false).unwrap();
        }
        tf.close().unwrap();
        let members = tf.members.clone();
        drop(tf);
        assert_eq!(members.len(), names.len());
        assert_eq!(members[5].kind, LNKTYPE);
        let want = python(&dir, &names);
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(got.len(), want.len());
        assert!(got == want, "tar bytes differ from Python's");
    }
}
