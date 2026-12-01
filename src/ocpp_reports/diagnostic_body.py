"""Bounded streaming body and archive validation for charger capabilities."""
from __future__ import annotations

import asyncio
import gzip
import re
import tarfile
import zipfile
from pathlib import PurePosixPath

from .diagnostic_requests import MAXIMUM, Rejected

EXPANDED = 256 * 1024 * 1024
MEMBERS = 4096
MIME = {"application/octet-stream", "application/zip", "application/x-gzip",
        "application/gzip", "application/x-tar"}


async def receive_body(request, target):
    from python_multipart import MultipartParser
    from python_multipart.multipart import parse_options_header

    length = request.headers.get("content-length")
    if length is not None and (not length.isdecimal() or not 0 < int(length) <= MAXIMUM):
        raise Rejected(413)
    mime, params = parse_options_header(request.headers.get("content-type","application/octet-stream"))
    parser = None
    ended = False
    parts = 0
    headers = {}
    field, value = bytearray(), bytearray()
    header_bytes = 0

    def append_header(buffer, data, start, end):
        nonlocal header_bytes
        header_bytes += end-start
        if header_bytes > 8192:
            raise Rejected(400)
        buffer.extend(data[start:end])

    def begin():
        nonlocal parts
        parts += 1
        if parts != 1:
            raise Rejected(400)

    def header_end():
        key = bytes(field).lower()
        if key in headers:
            raise Rejected(400)
        headers[key] = bytes(value)
        field.clear()
        value.clear()

    def headers_done():
        disposition, options = parse_options_header(headers.get(b"content-disposition",b""))
        if disposition != b"form-data" or not options.get(b"filename"):
            raise Rejected(400)

    def end():
        nonlocal ended
        ended = True

    if mime == b"multipart/form-data":
        boundary = params.get(b"boundary",b"")
        if not re.fullmatch(rb"[A-Za-z0-9'()+_,./:=? -]{1,70}",boundary):
            raise Rejected(400)
        parser = MultipartParser(boundary,{
            "on_part_begin":begin,
            "on_header_field":lambda d,s,e: append_header(field,d,s,e),
            "on_header_value":lambda d,s,e: append_header(value,d,s,e),
            "on_header_end":header_end,
            "on_headers_finished":headers_done,
            "on_part_data":lambda d,s,e: target.write(d[s:e]),
            "on_end":end,
        })
    elif mime.decode("ascii",errors="replace") not in MIME:
        raise Rejected(415)
    count = 0
    async with asyncio.timeout(150):
        async for chunk in request.stream():
            count += len(chunk)
            if count > MAXIMUM:
                raise Rejected(413)
            if parser:
                parser.write(chunk)
            else:
                target.write(chunk)
    if parser:
        parser.finalize()
        if not ended or parts != 1:
            raise Rejected(400)
    if (length is not None and count != int(length)) or target.tell() == 0:
        raise Rejected(400)
    target.seek(0)


def safe_name(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or "\x00" in name:
        raise ValueError("Unsafe archive member")


def consume(stream, limit):
    size = 0
    while chunk := stream.read(min(65536, limit-size+1)):
        size += len(chunk)
        if size > limit:
            raise ValueError("Expanded archive too large")
    return size



def validate_zip(stream):
    import struct
    stream.seek(0,2)
    stream.seek(max(0,stream.tell()-65557))
    tail = stream.read()
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or len(tail)-pos < 22:
        raise ValueError("Invalid zip directory")
    _,disk,first,count,entries,central_size,_,comment = struct.unpack_from("<4s4H2LH",tail,pos)
    if (pos >= 20 and tail[pos-20:pos-16] == b"PK\x06\x07") or disk or first or count != entries or not 0 < entries <= MEMBERS or central_size > 8*1024*1024 or len(tail)-pos != 22+comment:
        raise ValueError("Unsupported zip directory")
    with zipfile.ZipFile(stream) as archive:
        total = 0
        files = 0
        for member in archive.infolist():
            safe_name(member.filename)
            if member.flag_bits & 1 or ((member.external_attr >> 16) & 0o170000) not in (0,0o100000,0o040000):
                raise ValueError("Unsupported zip member")
            if member.is_dir():
                continue
            files += 1
            with archive.open(member) as content:
                total += consume(content,EXPANDED-total)
        if not files:
            raise ValueError("Empty archive")


def validate_tar(stream):
    # Fixed headers bound PAX/GNU metadata allocations.
    total, members, files = 0,0,0
    while True:
        block = stream.read(512)
        total += len(block)
        if len(block) != 512 or total > EXPANDED:
            raise ValueError("Incomplete or oversized tar")
        if not any(block):
            if stream.read(512) != bytes(512) or not files:
                raise ValueError("Invalid tar terminator")
            total += 512
            while chunk := stream.read(65536):
                total += len(chunk)
                if total > EXPANDED or any(chunk):
                    raise ValueError("Invalid tar padding")
            return
        member = tarfile.TarInfo.frombuf(block,"utf-8","surrogateescape")
        safe_name(member.name)
        members += 1
        if members > MEMBERS or member.size < 0:
            raise ValueError("Too many tar members")
        if member.type not in (tarfile.REGTYPE,tarfile.AREGTYPE,tarfile.DIRTYPE,tarfile.XHDTYPE,tarfile.XGLTYPE,tarfile.GNUTYPE_LONGNAME):
            raise ValueError("Unsupported tar member")
        if member.isfile():
            files += 1
        padded = (member.size+511)//512*512
        if total+padded > EXPANDED:
            raise ValueError("Expanded archive too large")
        if member.type in (tarfile.XHDTYPE,tarfile.XGLTYPE,tarfile.GNUTYPE_LONGNAME):
            if padded > 65536:
                raise ValueError("Tar metadata too large")
            data = stream.read(padded)
            if len(data) != padded:
                raise ValueError("Incomplete metadata")
            if member.type == tarfile.GNUTYPE_LONGNAME:
                safe_name(data[:member.size].rstrip(b"\0").decode("utf-8","surrogateescape"))
            else:
                for record in data[:member.size].splitlines():
                    if b" size=" in record or b" GNU.sparse" in record:
                        raise ValueError("Unsupported tar size override")
                    if b" path=" in record:
                        safe_name(record.split(b" path=",1)[1].decode("utf-8","surrogateescape"))
        else:
            remaining = padded
            while remaining:
                data = stream.read(min(65536,remaining))
                if not data:
                    raise ValueError("Incomplete tar member")
                remaining -= len(data)
        total += padded


def validate_archive(stream):
    """Read archive contents for CRC/structure; never extract or execute."""
    stream.seek(0)
    magic = stream.read(4)
    stream.seek(0)
    if magic.startswith(b"PK"):
        validate_zip(stream)
    elif magic.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=stream) as expanded:
            validate_tar(expanded)
    else:
        validate_tar(stream)
    stream.seek(0)
