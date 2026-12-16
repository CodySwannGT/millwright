"""Private operator commands independent of project workers and the factory controller."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_common import Invalid, NAME, directory, encode, lock, private, read, require, save, sha, valid
import account_factory
import factory_cloud as cloud


def parse():
    kind = sys.argv[1]
    parser = argparse.ArgumentParser(prog="millwright " + kind, description=__doc__,
                                     allow_abbrev=False, epilog="Also see millwright ci baseline --help.")
    sub = parser.add_subparsers(dest="op", required=True)
    if kind == "ci":
        sub.add_parser("example").add_argument("provider", choices=["aws"])
        init = sub.add_parser("init")
        init.add_argument("name")
        init.add_argument("--config", type=Path, required=True)
        for op in ("inspect", "prepare"):
            sub.add_parser(op).add_argument("name")
        activate = sub.add_parser("activate", allow_abbrev=False, help="Review or apply a separate GitHub enrollment")
        activate.add_argument("name")
        activate.add_argument("--app-id", required=True, type=int)
        activate.add_argument("--approve")
    sub.add_parser("list")
    for op in ("plan", "show", "deploy", "status", "steps"):
        cmd = sub.add_parser(op, allow_abbrev=False)
        cmd.add_argument("name")
        if op == "plan" and kind != "ci":
            cmd.add_argument("--config", type=Path, required=True)
        if op == "deploy":
            cmd.add_argument("--approve", required=True)
    args = parser.parse_args(sys.argv[2:])
    args.kind = kind
    return args


def handle(a):
    if a.op == "example":
        from runner_host import example
        return example()
    base = directory() / ("." + a.kind)
    base.mkdir(mode=0o700, exist_ok=True)
    private(base)
    if a.op == "list":
        return sorted(x.name for x in base.iterdir() if valid(NAME, x.name) and not x.is_symlink()
                      and (x / "config.json").is_file())
    require(valid(NAME, a.name), "invalid_name")
    path = base / a.name
    if hasattr(a, "config"):
        path.mkdir(mode=0o700, exist_ok=True)
    require(path.is_dir(), "unknown_registration")
    private(path)
    fd = lock(path)
    try:
        return operate(a, path)
    finally:
        os.close(fd)


def operate(a, path):
    if a.kind == "account":
        module = account_factory
    else:
        import runner_host as module
    config = path / "config.json"
    raw = read(getattr(a, "config", config))
    c = module.validate(raw) if a.kind == "account" else module.validate(raw, a.kind)
    if hasattr(a, "config"):
        if config.exists():
            require(read(config) == c, "registration_conflict")
        else:
            save(config, c)
        if a.op == "init":
            return dict(name=a.name, next="prepare")
    intent = path / "intent.json"
    if a.op in ("show", "steps"):
        return read(path / ("plan.json" if a.op == "show" else "status.json"))
    if a.op == "prepare":
        return cloud.prepare_cdk(path)
    if a.op == "inspect":
        return cloud.inspect(path, c)
    if a.op == "plan":
        require(not intent.exists(), "use_show_to_review_prior_intent")
        p = module.plan(path, c)
        save(path / "plan.json", p)
        return p
    p = read(path / "plan.json")
    digest = p.pop("plan_sha256")
    require(digest == sha(encode(p)) and p["config"] == sha(encode(c)) and p["name"] == a.name and
            p["kind"] == a.kind, "plan_changed")
    p["plan_sha256"] = digest
    if a.op == "deploy":
        require(a.approve == digest, "approval_mismatch")
        if a.kind == "account":
            return account_factory.create(path, c, p)
        receipt = path / "deployment.json"
        if receipt.exists():
            previous = read(receipt)
            require(previous["plan_sha256"] == digest, "existing_deployment")
            return dict(previous, replayed=True, next="Historical receipt. Run status for live readiness.")
        require(p["deployable"], "refresh_inspection_and_plan")
        require(intent.exists() or module.plan(path, c) == p, "plan_changed")
        result = cloud.deploy(path, c, p)
        result.update(plan_sha256=digest, config=p["config"], deployed=int(time.time()))
        save(receipt, result)
        return result
    if a.kind == "account":
        result = module.status(path, c)
    else:
        receipt = read(path / "deployment.json")
        require(receipt["plan_sha256"] == digest, "receipt_mismatch")
        if a.op == "activate":
            return module.activate(path, c, receipt, a)
        result = module.status(c, receipt)
    save(path / "status.json", result)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(dict(schema=1, ok=True, result=handle(parse())), indent=2))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Invalid) else "operator_input_or_transport_error"
        print(json.dumps(dict(schema=1, ok=False, reason=reason)))
        sys.exit(2)
