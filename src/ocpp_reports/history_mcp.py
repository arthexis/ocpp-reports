"""Minimal line-delimited MCP stdio adapter, private OS account only."""

import json
import sys
from .history import require, run


def serve(database, stage, enable_execute):
    catalog = {}
    for operation in ("validate", "preview", "import", "rollback"):
        write = operation in ("import", "rollback")
        if write and not enable_execute:
            continue
        keys = ["source_id", "charge_point_id", "sha256"] + (
            ["preview"] if write else []
        )
        catalog["history_" + operation] = dict(
            name="history_" + operation,
            description=operation + " staged IOCharger evidence",
            annotations=dict(
                readOnlyHint=not write, destructiveHint=write, openWorldHint=False
            ),
            inputSchema=dict(
                type="object",
                required=keys,
                additionalProperties=False,
                properties={k: dict(type="string") for k in keys},
            ),
        )
    while line := sys.stdin.buffer.readline(16385):
        if len(line) > 16384:
            return
        reply = dict(jsonrpc="2.0", id=None)
        try:
            request = json.loads(line)
            require(request["jsonrpc"] == "2.0")
            if "id" not in request:
                continue
            reply["id"] = request["id"]
            require(type(reply["id"]) in (str, int))
            method = request["method"]
            if method == "initialize":
                result = dict(
                    protocolVersion="2025-06-18",
                    capabilities=dict(tools={}),
                    serverInfo=dict(name="reports-history", version="1"),
                )
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = dict(tools=list(catalog.values()))
            elif method == "tools/call":
                params = request["params"]
                name = params["name"]
                args = params["arguments"]
                require(set(args) == set(catalog[name]["inputSchema"]["required"]))
                require(all(type(v) is str for v in args.values()))
                value = run(
                    database, stage, action=name.removeprefix("history_"), **args
                )
                result = dict(
                    content=[dict(type="text", text=json.dumps(value))],
                    isError=not value["valid"],
                )
            else:
                print(
                    json.dumps(
                        {**reply, "error": dict(code=-32601, message="Unknown method")}
                    ),
                    flush=True,
                )
                continue
            reply["result"] = result
        except Exception:
            reply["error"] = dict(code=-32602, message="History operation refused")
        print(json.dumps(reply), flush=True)
