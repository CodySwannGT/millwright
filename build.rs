//! Keep the Mac executable independent of where the Rust toolchain is installed.
//!
//! Apple's linker writes a debug map naming every object it links, including
//! the standard library's archives inside the toolchain folder, and derives
//! the executable's LC_UUID from it before rustc strips the map again. So a
//! toolchain under another home gave a different UUID and different package
//! bytes. Without the map, the same source and toolchain version give the same
//! bytes wherever the toolchain lives, so an isolated early build can be
//! compared with the release build byte for byte.

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        println!("cargo:rustc-link-arg-bins=-Wl,-S");
    }
}
