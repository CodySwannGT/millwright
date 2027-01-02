//! Python's `stat` mode bits as the `u32` that `std::fs::Metadata::mode()` returns. `libc`'s are
//! `mode_t`, which is `u16` on macOS and `u32` on Linux, so a cast is needed on one and
//! unnecessary on the other.
#![allow(clippy::unnecessary_cast)]

pub const S_IFMT: u32 = libc::S_IFMT as u32;
pub const S_IFREG: u32 = libc::S_IFREG as u32;
pub const S_IFDIR: u32 = libc::S_IFDIR as u32;
pub const S_IFIFO: u32 = libc::S_IFIFO as u32;
pub const S_IFLNK: u32 = libc::S_IFLNK as u32;
pub const S_IFCHR: u32 = libc::S_IFCHR as u32;
pub const S_IFBLK: u32 = libc::S_IFBLK as u32;
pub const S_IFSOCK: u32 = libc::S_IFSOCK as u32;
pub const S_ISUID: u32 = libc::S_ISUID as u32;
pub const S_ISGID: u32 = libc::S_ISGID as u32;
pub const S_ISVTX: u32 = libc::S_ISVTX as u32;
