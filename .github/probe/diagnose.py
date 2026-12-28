#!/usr/bin/env python3
"""Compare a built package with the official one member by member, and for a
differing binary, say where it differs. Prints JSON; uploads nothing else.
Usage: diagnose.py BUILT.tar.gz OFFICIAL.tar.gz"""
import hashlib, json, platform, subprocess, sys, tarfile, tempfile
from pathlib import Path

def members(path):
    with tarfile.open(path, "r:gz") as tf:
        return {m.name: (m.mode, tf.extractfile(m).read()) for m in tf}

def sh(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
    except Exception as e:  # tool missing on this host
        return f"unavailable: {e}"

built, official = members(sys.argv[1]), members(sys.argv[2])
out = dict(only_built=sorted(set(built) - set(official)), only_official=sorted(set(official) - set(built)),
           differing=[])
for name in sorted(set(built) & set(official)):
    (bm, bd), (om, od) = built[name], official[name]
    if (bm, bd) == (om, od):
        continue
    row = dict(path=name, mode=[oct(bm), oct(om)], size=[len(bd), len(od)],
               sha256=[hashlib.sha256(bd).hexdigest(), hashlib.sha256(od).hexdigest()])
    if len(bd) == len(od):
        offs = [i for i in range(len(bd)) if bd[i] != od[i]]
        row["differing_bytes"] = len(offs)
        runs = []
        for i in offs:
            if runs and i <= runs[-1][1] + 16:
                runs[-1][1] = i
            else:
                runs.append([i, i])
        row["differing_runs"] = [[a, b, bd[a:b + 1][:48].hex(), od[a:b + 1][:48].hex()] for a, b in runs[:40]]
        row["run_count"] = len(runs)
    if name == "bin/millwright":
        with tempfile.TemporaryDirectory() as t:
            b, o = Path(t, "built"), Path(t, "official")
            b.write_bytes(bd); o.write_bytes(od)
            for f in (b, o):
                f.chmod(0o755)
            if platform.system() == "Darwin":
                tools = {"load_commands": ("otool", "-l"), "codesign": ("codesign", "-dvvv"),
                         "sections": ("size", "-m")}
            else:
                tools = {"sections": ("readelf", "-SW"), "notes": ("readelf", "-n"),
                         "comment": ("readelf", "-p", ".comment"), "dynamic": ("readelf", "-dW")}
            diag = {}
            for key, cmd in tools.items():
                tb = sh(*cmd, str(b)).replace(str(b), "BIN").splitlines()
                to = sh(*cmd, str(o)).replace(str(o), "BIN").splitlines()
                if cmd[0] == "codesign":
                    tb = sh(*cmd, str(b)) + subprocess.run(cmd + (str(b),), capture_output=True, text=True).stderr
                    to = sh(*cmd, str(o)) + subprocess.run(cmd + (str(o),), capture_output=True, text=True).stderr
                    tb = tb.replace(str(b), "BIN").splitlines(); to = to.replace(str(o), "BIN").splitlines()
                diag[key] = dict(built_only=[l for l in tb if l not in to][:60],
                                 official_only=[l for l in to if l not in tb][:60])
            row["binary"] = diag
    out["differing"].append(row)
out["identical_members"] = len(set(built) & set(official)) - len(out["differing"])
json.dump(out, sys.stdout, indent=1, sort_keys=True)
print()
