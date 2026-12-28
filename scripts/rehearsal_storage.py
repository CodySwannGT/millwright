"""Reviewed bounds for one Linux disk rehearsal. Observe both volumes at every transition."""

import os
from pathlib import Path
import stat
import sys

from factory_common import VERSION, encode, private, read, require, sha, valid


def volume(path):
    require(sys.platform == "linux", "linux_staging_required")
    fs = os.statvfs(path)
    require(getattr(fs, "f_fsid", 0) and fs.f_frsize > 0, "unknown_filesystem")
    return dict(device=path.stat().st_dev, filesystem=fs.f_fsid, free=fs.f_bavail * fs.f_frsize)


def inspect(home, directory, destination):
    bindings, available = {}, {}
    for name, path in (("home", home), ("scratch", directory), ("destination", destination)):
        if name == "scratch" and directory is None:
            continue
        require(path.is_absolute() and path == path.resolve(), "canonical_directory_required")
        private(path)
        v = volume(path)
        available[name] = v.pop("free")
        bindings[name] = dict(v, path=str(path), inode=path.stat().st_ino)
    if directory is not None:
        require(stat.S_IMODE(directory.stat().st_mode) == 0o700, "private_scratch_required")
    for key in ("device", "filesystem"):
        target = bindings["destination"][key]
        require(bindings["home"][key] != target and (directory is None or bindings["scratch"][key] == target),
                "separate_staging_volume_required")
    return bindings, available


def propose(path, home, controller, image, output, recipient, disk, *, handoff=False):
    require(disk and valid("sha256:[0-9a-f]{64}", image), "pinned_disk_guest_required")
    private(path.parent)
    spec = read(path)
    sizes = {"material", "limit", "expanded", "spare", "data_spare"}
    require(isinstance(spec, dict), "invalid_staging_plan")
    staged = not handoff or "directory" in spec
    fields = sizes | {"request"} | ({"directory"} if staged else set())
    require(set(spec) == fields and valid("rehearse-[a-f0-9]{32}", spec["request"])
            and all(type(spec[k]) is int and 0 < spec[k] < 2**60 for k in sizes), "invalid_staging_plan")
    folder = None
    if staged:
        require(isinstance(spec["directory"], str), "invalid_staging_plan")
        folder = Path(spec["directory"])
        require(str(folder) == spec["directory"] and not folder.is_relative_to(home)
                and not home.is_relative_to(folder), "invalid_staging_path")
    bindings, _ = inspect(home, folder, output.parent)
    device = bindings["destination"]
    limit, spare = spec["limit"], spec["spare"]
    cipher = limit + (limit + 49) // 50 + (16 << 20)
    allocated = cipher
    if handoff:
        fs = os.statvfs(output.parent)
        block = max(fs.f_bsize, fs.f_frsize)
        require(block > 0, "unknown_filesystem")
        allocated = ((cipher + block - 1) // block) * block
    # With an explicit handoff, two host streams plus one incoming guest stream
    # become one host stream plus two guest streams. Recheck during the transition.
    guest = dict(device=device["device"], filesystem=device["filesystem"], reserve=spare,
                 required=spare + (allocated if handoff else 2*cipher) + 2*max(spec["expanded"], limit))
    plan = dict(schema=1, op="backup.staged" if staged else "backup", version=VERSION, image=image,
                controller=controller, disk=disk, output=str(output), recipient=recipient, bindings=bindings,
                spec=spec, guest=guest, ciphertext_limit=cipher, peak=2*allocated + guest["required"],
                data_required=spec["material"] + spec["data_spare"])
    if staged:
        scratch = dict(directory=str(folder), device=device["device"], inode=bindings["scratch"]["inode"],
                       limit=limit, reserve=spare + 2*allocated)
        plan.update(scratch=scratch, material=dict(limit=spec["material"], reserve=spec["data_spare"]),
                    expansion=dict(limit=spec["expanded"]), peak=max(limit + scratch["reserve"], plan["peak"]))
    else:
        # Ordinary capture keeps the frozen tar on the controller volume.
        plan["data_required"] += limit
    if handoff:
        plan["handoff"] = dict(phase="close_trial_before_restore", per_stream=allocated)
    return plan


def check(plan, phase):
    home = Path(plan["bindings"]["home"]["path"])
    folder = Path(plan["scratch"]["directory"]) if "scratch" in plan else None
    bindings, free = inspect(home, folder, Path(plan["output"]).parent)
    require(bindings == plan["bindings"], "staging_volume_changed")
    spec = plan["spec"]
    db = (home / "state.db").lstat()
    require(stat.S_ISREG(db.st_mode) and db.st_dev == home.stat().st_dev, "unexpected_database")
    if phase == "capture":
        require(0 < db.st_size <= min(spec["material"], spec["limit"], spec["expanded"]),
                "recalculate_storage_bounds")
    data = plan["data_required"] if phase == "capture" else spec["data_spare"]
    minimum = dict(capture=plan["peak"], restore=plan["guest"]["required"],
                   handoff=plan["guest"]["required"], done=spec["spare"])[phase]
    require(free["home"] >= data and min(n for key, n in free.items() if key != "home") >= minimum,
            "insufficient_" + phase + "_capacity")
    return free


def captured(plan, archive):
    for key in (("scratch", "material", "expansion") if plan["op"] == "backup.staged" else ()):
        receipt = archive.get(key)
        require(isinstance(receipt, dict) and receipt.get("plan") == sha(encode(plan[key]))
                and type(receipt.get("bytes")) is int and 0 < receipt["bytes"] <= plan[key]["limit"],
                "invalid_staging_receipt")
    require(all(type(v.get("bytes")) is int and 0 < v["bytes"] <= plan["ciphertext_limit"]
                for v in (archive, archive["rehearsal"])), "invalid_staging_receipt")
