#!/bin/sh
# Print the build toolchain as JSON on stdout (no secrets, no paths beyond tool locations).
python3 - "$@" <<'PY'
import json, platform, shutil, subprocess, sys, zlib
def sh(cmd):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
        return (r.stdout + r.stderr).strip()[:2000]
    except Exception as e:
        return f"unavailable: {e}"
info = dict(platform=platform.platform(), machine=platform.machine(),
    python=sys.version, zlib=[zlib.ZLIB_VERSION, getattr(zlib, "ZLIB_RUNTIME_VERSION", None)],
    rustc=sh("rustc -vV"), cargo=sh("cargo -V"), cc=sh("cc --version | head -2"),
    node=sh("node -v"), npm=sh("npm -v"), git=sh("git --version"), umask=sh("umask"))
if platform.system() == "Darwin":
    info.update(sw_vers=sh("sw_vers"), xcode=sh("xcodebuild -version"), xcode_select=sh("xcode-select -p"),
        sdk=sh("xcrun --sdk macosx --show-sdk-version"), ld=sh("ld -v 2>&1 | head -3"),
        xcodes=sh("ls -d /Applications/Xcode*.app"))
else:
    info.update(os_release=sh("cat /etc/os-release | head -4"), ld=sh("ld --version | head -1"))
for a in sys.argv[1:]:
    k, v = a.split("=", 1)
    info[k] = v
json.dump(info, sys.stdout, indent=1, sort_keys=True)
PY
