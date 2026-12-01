"""Start the collector with credentials from a root-managed JSON file."""
from __future__ import annotations

import logging
from copy import deepcopy
from urllib.parse import unquote
from pathlib import Path

import typer

from .collector import create_collector


class DiagnosticAccessFilter(logging.Filter):
    """Drop capability-bearing request paths, including malformed requests."""
    def filter(self, record):
        return "/api/diagnostics/uploads/" not in unquote(record.getMessage())


def serve_collector(database: Path, credentials_file: Path, host: str, port: int) -> None:
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("Collector must bind to loopback behind an HTTPS proxy")
    from .collector_config import load_collector_config
    credentials = load_collector_config(credentials_file)
    import uvicorn
    # Configure the handler filter through dictConfig; uvicorn.run would
    # otherwise replace a filter added to the logger before startup.
    log_config = deepcopy(uvicorn.config.LOGGING_CONFIG)
    log_config["filters"] = {"diagnostic_capabilities": {"()": DiagnosticAccessFilter}}
    log_config["handlers"]["access"]["filters"] = ["diagnostic_capabilities"]
    uvicorn.run(create_collector(database, credentials), host=host, port=port, log_config=log_config)
