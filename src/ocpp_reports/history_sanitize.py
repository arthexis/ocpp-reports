"""Offline, one-way minimization. No network, logging or database access."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
import os
import stat

FORMAT = "interface-json-sanitized"
VERSION = "io-scalar-v1"
SCALARS = "transactionId connectorId startTime stopTime meterStart meterStop startSoC stopSoC syncStart syncStop reason".split()
LIMIT = 32 << 20


def check(value):
    if not value:
        raise ValueError("Invalid acquisition")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    check(len(dict(pairs)) == len(pairs))
    return dict(pairs)


def hexadecimal(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def row_hashes(text):
    # Walk the original UTF-8 array, preserving whitespace inside each object.
    decoder = json.JSONDecoder()

    def skip(i):
        while text[i] in " \n\r\t":
            i += 1
        return i

    i = skip(0) + 1
    while True:
        key, i = decoder.raw_decode(text, skip(i))
        i = skip(skip(i) + 1)
        if key == "data":
            break
        _, i = decoder.raw_decode(text, i)
        i = skip(i) + 1
    while text[i] != "]":
        start = skip(i + 1)
        _, i = decoder.raw_decode(text, start)
        check(i - start <= 262144)
        yield sha(text[start:i].encode())
        i = skip(i)


def validate(row):
    check(
        set(row)
        == set(SCALARS) | {"startTimeStr", "stopTimeStr", "sample_count", "raw_sha256"}
    )
    check(all(type(row[k]) is int and abs(row[k]) < 2**53 for k in SCALARS))
    check(type(row["sample_count"]) is int and 0 <= row["sample_count"] <= 262144)
    check(hexadecimal(row["raw_sha256"]))
    for edge in ("start", "stop"):
        key = edge + "TimeStr"
        dt = datetime.fromisoformat(row[key])
        check(
            dt.tzinfo
            and dt.isoformat() == row[key]
            and abs(dt.timestamp() - row[edge + "Time"]) <= 1
        )


def derive(data, expected, source, charger):
    check(len(data) <= LIMIT and sha(data) == expected)
    text = data.decode("utf8")
    envelope = json.loads(text, object_pairs_hook=unique)
    check(
        type(envelope["code"]) is int
        and envelope["code"] in (0, 200)
        and isinstance(envelope["message"], str)
    )
    rows = envelope["data"]
    check(isinstance(rows, list) and 0 < len(rows) <= 2048)
    output = []
    for raw, h in zip(rows, row_hashes(text), strict=True):
        for key in (
            "chargePointId",
            "charge_point_id",
            "charger_id",
            "chargerId",
            "sourceId",
            "source_id",
        ):
            check(
                raw.get(key, source if key in ("sourceId", "source_id") else charger)
                == (source if key in ("sourceId", "source_id") else charger)
            )
        check(isinstance(raw["MeterValues"], list))
        row = {k: raw[k] for k in SCALARS}
        for k in ("startTimeStr", "stopTimeStr"):
            row[k] = datetime.fromisoformat(raw[k].replace("Z", "+00:00")).isoformat()
        row.update(raw_sha256=h, sample_count=len(raw["MeterValues"]))
        validate(row)
        output.append(row)
    return json.dumps(
        dict(
            format=FORMAT,
            transformation=VERSION,
            original_sha256=expected,
            source_id=source,
            charge_point_id=charger,
            count=len(output),
            data=output,
        ),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def verify(data, meta):
    obj = json.loads(data, object_pairs_hook=unique)
    fields = {
        "format",
        "transformation",
        "original_sha256",
        "source_id",
        "charge_point_id",
        "count",
    }
    check(set(obj) == fields | {"data"} and all(obj[k] == meta[k] for k in fields))
    check(
        obj["format"] == FORMAT
        and obj["transformation"] == VERSION
        and hexadecimal(obj["original_sha256"])
    )
    check(
        meta["attested"] is True
        and sha(data) == meta["sha256"] != obj["original_sha256"]
    )
    rows = obj["data"]
    check(
        isinstance(rows, list)
        and type(obj["count"]) is int
        and 0 < len(rows) == obj["count"] <= 2048
    )
    for row in rows:
        validate(row)
    return rows


def stage_copy(path, directory, expected, source, charger):
    directory = Path(directory)
    st = directory.lstat()
    check(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.geteuid()
        and not st.st_mode & 0o077
    )
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        st = os.fstat(f.fileno())
        check(
            stat.S_ISREG(st.st_mode)
            and not st.st_mode & 0o077
            and st.st_uid == os.geteuid()
        )
        data = derive(f.read(LIMIT + 1), expected, source, charger)
    target = directory / (sha(data) + ".sanitized.json")
    with os.fdopen(
        os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
    ) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return dict(
        original_sha256=expected,
        sha256=sha(data),
        count=json.loads(data)["count"],
        transformation=VERSION,
        format=FORMAT,
        bytes=len(data),
    )
