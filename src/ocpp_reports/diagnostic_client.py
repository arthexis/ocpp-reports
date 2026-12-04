"""Private machine-to-machine client for CSMS, using the existing Reports identity."""
from __future__ import annotations

import json
import os
import stat
import socket
import ssl
import tomllib
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler, HTTPSHandler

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


LAB_ROOT=Path("/var/lib/ocpp-controller/diagnostic-lab")
LAB_SOURCE="diagnostic-lab"
LAB_CP="SIM-DIAG-001"


def _lab_file(path,limit):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=0
                or info.st_mode&0o027 or info.st_nlink!=1 or info.st_size>limit):
            raise ValueError("Protected diagnostic lab configuration required")
        with os.fdopen(fd,"rb",closefd=False) as stream:
            data=stream.read(limit+1)
        if len(data)>limit:
            raise ValueError("Invalid diagnostic lab configuration")
        return data
    finally:
        os.close(fd)


def lab_settings():
    if socket.gethostname().split(".")[0]!="gway-001" or os.geteuid()==0:
        raise ValueError("Diagnostic lab unavailable")
    for directory in (LAB_ROOT.parent,LAB_ROOT,LAB_ROOT/"reports"):
        info=directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:
            raise ValueError("Protected diagnostic lab directory required")
    config=LAB_ROOT/"reports"
    doc=tomllib.loads(_lab_file(config/"forwarder.toml",4096).decode("utf-8"))
    if set(doc)!={"forwarder"} or type(doc["forwarder"]) is not dict:
        raise ValueError("Invalid diagnostic lab configuration")
    d=doc["forwarder"]
    if (set(d)!={"source_id","endpoint","token"} or d["source_id"]!=LAB_SOURCE
            or not isinstance(d["token"],str) or not 32<=len(d["token"])<=512
            or any(ord(ch)<=32 or ord(ch)>=127 for ch in d["token"])):
        raise ValueError("Invalid diagnostic lab identity")
    endpoint=d["endpoint"]
    u=urlsplit(endpoint)
    if (u.scheme!="https" or u.hostname!="127.0.0.1" or u.port is None
            or u.port<49152 or endpoint!=f"https://127.0.0.1:{u.port}/api/replication"):
        raise ValueError("Invalid diagnostic lab Collector")
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=_lab_file(config/"ca.pem",65536).decode("ascii"))
    return (LAB_SOURCE,d["token"],f"https://127.0.0.1:{u.port}"),context


def exchange(config,method,path,payload=None,*,context=None):
    source,token,origin = config
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        request = Request(origin+path,data=body,method=method,
                          headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/json"})
        handlers=[ProxyHandler({}),NoRedirect()]
        if context is not None:
            handlers.append(HTTPSHandler(context=context))
        with build_opener(*handlers).open(request,timeout=8) as response:
            raw = response.read(16385)
        if len(raw)>16384:
            raise ValueError()
        result = json.loads(raw)
        if not isinstance(result,dict):
            raise ValueError()
        return result
    except (HTTPError,URLError,OSError,ValueError):
        raise ValueError("Collector diagnostic request unavailable") from None


def perform(message,config=None,*,transport=None):
    transport=exchange if transport is None else transport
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
        response = transport(config,"POST","/api/diagnostics/requests",{"source_id":source,"cp":cp,"request_id":rid})
    elif operation in ("status","revoke") and set(message)=={"operation","source_id","origin","request_id"}:
        response = transport(config,"GET" if operation=="status" else "DELETE",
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
        message=json.loads(raw)
        if type(message) is dict and "lab" in message:
            if message.pop("lab") is not True or message.get("operation") not in ("identity","reserve","status"):
                raise ValueError("Invalid lab operation")
            if message.get("operation")=="reserve" and message.get("cp")!=LAB_CP:
                raise ValueError("Invalid lab charger")
            config,context=lab_settings()
            result=perform(message,config,transport=lambda *args:exchange(*args,context=context))
            # A status response must also belong to the exact synthetic CP.
            if message.get("operation")=="status" and result["response"].get("cp")!=LAB_CP:
                raise ValueError("Invalid lab receipt")
        else:
            result = perform(message)
        output = json.dumps(result,separators=(",",":"))
        if len(output)>16384:
            return 2
        print(output)
        return 0
    except (OSError,ValueError,KeyError,TypeError):
        return 1
