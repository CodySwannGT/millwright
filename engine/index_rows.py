"""Portable source indexes. Each packed revision can be read independently."""

import json
import zlib

from core import Error, digest, read_artifact, require

MAX_BYTES = 64 * 1024 * 1024
CODEC = "zlib-json-v1"


def unpack(record, stored):
    spec = record["row_encoding"]
    require(isinstance(spec, dict) and set(spec) == {"codec", "bytes", "sha256"}
            and spec["codec"] == CODEC, "INCOMPATIBLE")
    size = spec["bytes"]
    require(type(size) is int and 0 < len(stored) < size <= MAX_BYTES, "invalid_index")
    inflater = zlib.decompressobj()
    try:
        data = inflater.decompress(stored, size + 1)
        require(inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail
                and len(data) == size and digest(data) == spec["sha256"], "invalid_index")
    except zlib.error as exc:
        raise Error("invalid_index") from exc
    return data


def decode(record, stored):
    if "row_encoding" not in record:
        return json.loads(stored)
    try:
        rows = json.loads(unpack(record, stored))
    except (ValueError, RecursionError) as exc:
        raise Error("invalid_index") from exc
    require(isinstance(rows, list) and type(record.get("rows")) is int and len(rows) == record["rows"],
            "invalid_index")
    sources = record.get("sources")
    require(isinstance(sources, dict), "invalid_index")
    fields = ("repo", "revision", "path", "kind", "text")
    for row in rows:
        require(isinstance(row, dict) and all(isinstance(row.get(k), str) for k in fields)
                and type(row.get("line")) is int and row["line"] >= 0
                and row["revision"] == sources.get(row["repo"]), "invalid_index")
    return rows


def read(c, record):
    if "row_encoding" in record:
        require(c.db.execute("pragma user_version").fetchone()[0] >= 4, "INCOMPATIBLE")
    return decode(record, c.read(record["blob"]))


def check_restore(c, directory, version):
    """Validate the incoming index before moving files or transferring the writer."""
    verified = set()

    def check(record, current):
        if "row_encoding" not in record:
            return
        require(version >= 4, "INCOMPATIBLE")
        key = digest([record["blob"], record["row_encoding"]])
        if current:
            decode(record, read_artifact(directory, record["blob"]))
        elif key not in verified:
            # A retired revision still owns its artifact. Check its canonical bytes once.
            unpack(record, read_artifact(directory, record["blob"]))
        verified.add(key)

    for record in c.all("index"):
        check(record, True)
    if version >= 4:
        for event in c.db.execute("select data from events where kind='index'"):
            check(json.loads(event[0])["body"], False)
