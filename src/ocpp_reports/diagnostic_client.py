"""Private machine-to-machine client for CSMS, using the existing Reports identity."""
from __future__ import annotations

import json
import os
import stat
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

from .diagnostic_archive import validate
from .diagnostic_requests import ID
from .forwarder_config import DEFAULT_FORWARDER_CONFIG, load_forwarder_config


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def settings():
    p = DEFAULT_FORWARDER_CONFIG
    info = p.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o027:
        raise ValueError("Protected Reports configuration required")
    d = load_forwarder_config(p)
    u = urlsplit(d["endpoint"])
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or u.path.rstrip("/") != "/api/replication":
        raise ValueError("Verified HTTPS Collector required")
    return d["source_id"],d["token"],urlunsplit((u.scheme,u.netloc,"","",""))


def exchange(config,method,path,payload=None):
    source,token,origin = config
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        request = Request(origin+path,data=body,method=method,
                          headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/json"})
        with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=8) as response:
            raw = response.read(16385)
        if len(raw)>16384:
            raise ValueError()
        result = json.loads(raw)
        if not isinstance(result,dict):
            raise ValueError()
        return result
    except (HTTPError,URLError,OSError,ValueError):
        raise ValueError("Collector diagnostic request unavailable") from None


def perform(message,config=None):
    if not isinstance(message,dict):
        raise ValueError("Invalid helper request")
    config = settings() if config is None else config
    source,_,origin = config
    operation = message.get("operation")
    if operation == "identity" and set(message)=={"operation"}:
        return {"source_id":source,"origin":origin}
    if message.get("source_id") != source or message.get("origin") != origin:
        raise ValueError("Source identity changed")
    rid = message.get("request_id")
    if not isinstance(rid,str) or not ID.fullmatch(rid):
        raise ValueError("Invalid request ID")
    if operation == "reserve" and set(message)=={"operation","source_id","origin","request_id","cp"}:
        cp = message["cp"]
        if not isinstance(cp,str):
            raise ValueError("Invalid CP")
        validate(source,cp)
        response = exchange(config,"POST","/api/diagnostics/requests",{"source_id":source,"cp":cp,"request_id":rid})
    elif operation in ("status","revoke") and set(message)=={"operation","source_id","origin","request_id"}:
        response = exchange(config,"GET" if operation=="status" else "DELETE",
                            "/api/diagnostics/requests/"+rid+"?"+urlencode({"source_id":source}))
    else:
        raise ValueError("Invalid helper operation")
    return {"source_id":source,"origin":origin,"response":response}


def run():
    """Only a bounded pipe protocol; never print capabilities to a terminal."""
    if sys.stdin.isatty() or sys.stdout.isatty():
        return 2
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw)>4096:
            return 2
        result = perform(json.loads(raw))
        output = json.dumps(result,separators=(",",":"))
        if len(output)>16384:
            return 2
        print(output)
        return 0
    except (OSError,ValueError,KeyError,TypeError):
        return 1
