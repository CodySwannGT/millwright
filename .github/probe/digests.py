#!/usr/bin/env python3
"""Digest a release package without extracting it: package sha256, plus
path, mode, size, sha256 (and tar header fields) for every member."""
import gzip, hashlib, json, sys, tarfile

def digest(path, label):
    raw = open(path, "rb").read()
    tar = gzip.decompress(raw)
    out = dict(label=label, package=path.rsplit("/", 1)[-1],
               package_sha256=hashlib.sha256(raw).hexdigest(),
               package_size=len(raw),
               tar_sha256=hashlib.sha256(tar).hexdigest(),
               gzip_header=raw[:10].hex(), members=[])
    files = {}
    with tarfile.open(path, "r:gz") as tf:
        for m in tf:
            data = tf.extractfile(m).read() if m.isfile() else b""
            h = hashlib.sha256(data).hexdigest()
            out["members"].append(dict(path=m.name, mode=oct(m.mode), size=m.size, sha256=h,
                                       type=m.type.decode(), mtime=m.mtime, uid=m.uid, gid=m.gid,
                                       uname=m.uname, gname=m.gname))
            files[m.name] = [h, bool(m.mode & 0o111)]
    out["member_count"] = len(out["members"])
    # Same formula as release.py's manifest "files" field.
    out["files_manifest_hash"] = hashlib.sha256(
        json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return out

if __name__ == "__main__":
    out = digest(sys.argv[1], sys.argv[2])
    for extra in sys.argv[3:]:  # name=path.json pairs: toolchain and diagnostics
        key, path = extra.split("=", 1)
        out[key] = json.load(open(path))
    json.dump(out, sys.stdout, indent=1, sort_keys=True)
    print()
