"""Run installed Linux checks with separate unittest processes and retain each raw transcript."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile
import time

START = b"MW-SUITE "
END = b"MW-END\n"
COMMAND = "python3 -IB /source/linux_suite.py run "
NAMES = ("linux-check.log", "public-linux.log")


def require(ok, why):
    if not ok:
        raise ValueError(why)


def groups(selectors):
    result = {}
    require(selectors and len(set(selectors)) == len(selectors), "missing or duplicate selectors")
    for name in selectors:
        require(re.fullmatch(r"test_\w+(?:\.\w+\.test\w+)?", name), name)
        result.setdefault(name.split(".")[0], []).append(name)
    return result


def validate(body, selected):
    text = body.decode()
    ids = [case for _, case in re.findall(r"^(test\w*) \((\w+\.\w+\.\1)\)", text, re.M)]
    require(ids and len(set(ids)) == len(ids), "empty or duplicate test")
    require(re.findall(r"^Ran (\d+) tests? in ", text, re.M) == [str(len(ids))], "test count")
    require(re.findall(r"^OK.*$", text, re.M) == ["OK"], "missing clean outcome")
    require(not re.search(r"^FAILED|\.\.\. (?:skipped|ERROR|FAIL|expected failure|unexpected success)", text, re.M),
            "incomplete outcome")
    if len(selected) == 1 and "." not in selected[0]:
        require(all(case.startswith(selected[0]+".") for case in ids), "wrong module")
    else:
        require(set(ids) == set(selected), "method selection")
    return set(ids)


def worker(selected):
    with tempfile.TemporaryDirectory(prefix="mw-installed-") as temp:
        # Never share a controller home between concurrent modules.
        env = dict(os.environ, MW_HOME=str(Path(temp)/"home"))
        env.pop("MW_LANES", None)
        start = time.monotonic()
        p = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", *selected], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p, time.monotonic()-start


def run(selectors):
    started = time.monotonic()
    lanes = os.environ.get("MW_LANES", "3")
    require(re.fullmatch("[1-8]", lanes), "lanes")
    jobs = groups(selectors)
    # The real expiry transition gets an uncontended slot, including both CLI startups.
    timed = jobs.pop("test_capabilities", None)
    failures = []
    def collect(module, selected, result):
        p, seconds = result
        meta = dict(module=module, status=p.returncode, seconds=round(seconds, 4), size=len(p.stdout),
                    sha256=hashlib.sha256(p.stdout).hexdigest())
        sys.stdout.buffer.write(START + json.dumps(meta, sort_keys=True).encode() + b"\n" + p.stdout + END)
        sys.stdout.buffer.flush()
        try:
            require(p.returncode == 0, module)
            validate(p.stdout, selected)
        except ValueError:
            failures.append(module)

    with concurrent.futures.ThreadPoolExecutor(max_workers=int(lanes)) as pool:
        pending = {pool.submit(worker, selection): key for key, selection in jobs.items()}
        for job in concurrent.futures.as_completed(pending):
            key = pending[job]
            collect(key, jobs[key], job.result())
    if timed:
        collect("test_capabilities", timed, worker(timed))
    require(not failures, "failed modules: " + ", ".join(failures))
    cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
    result = dict(elapsed=time.monotonic()-started, child_cpu=cpu.ru_utime+cpu.ru_stime,
                  modules=len(jobs)+int(bool(timed)), lanes=int(lanes))
    print("MW-TIMING " + json.dumps(result, sort_keys=True), flush=True)


def invocation(directory):
    lines = (directory/"linux-check.sh").read_text().splitlines()
    commands = [line.strip()[len(COMMAND):] for line in lines if line.strip().startswith(COMMAND)]
    require(len(commands)==1, "missing or ambiguous installed command")
    return groups(commands[0].split())


def cases(path):
    """Independently check every byte-counted block against the sealed invocation."""
    remaining = invocation(path.parent)
    data = path.read_bytes()
    require(data.rstrip().endswith(b"\nPASS"), "missing Linux service check")
    offset = data.find(START)
    require(offset>0 and data[offset-1:offset]==b"\n", "missing suite records")
    require(not re.search(rb"^(?:test\w+ \(|Ran |OK|FAILED)", data[:offset], re.M), "unframed results")
    found = set()
    while data.startswith(START, offset):
        end = data.index(b"\n", offset)
        meta = json.loads(data[offset+len(START):end])
        module = meta["module"]
        require(module in remaining and type(meta["status"]) is int and meta["status"]==0, module)
        require(type(meta["size"]) is int and meta["size"]>0, "empty test log")
        offset = end+1+meta["size"]
        body = data[end+1:offset]
        require(data.startswith(END, offset) and hashlib.sha256(body).hexdigest()==meta["sha256"], module)
        ids = validate(body, remaining.pop(module))
        require(not ids.intersection(found), "duplicate test")
        found.update(ids)
        offset += len(END)
    require(not remaining and re.fullmatch(rb"MW-TIMING [^\n]+\nPASS\n", data[offset:]), "missing or extra suite records")
    return found


if __name__ == "__main__":
    if sys.argv[1:2] == ["run"]:
        run(sys.argv[2:])
    elif len(sys.argv)==3 and sys.argv[1]=="count":
        print(len(cases(Path(sys.argv[2]))))
    else:
        raise SystemExit("Expected run SELECTORS or count LOG")
