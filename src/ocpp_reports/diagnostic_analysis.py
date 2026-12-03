"""Deterministic, bounded findings over text prefixes of validated archives.

No external calls, persistence, extraction, vendor-specific diagnosis or
interpretation of credentials. Each matched line belongs to one category.
"""
from __future__ import annotations

import re

MAX_FILES = 16
MAX_FILE_BYTES = 128 * 1024
MAX_TOTAL_BYTES = 1024 * 1024
MAX_REFERENCES = 3
MAX_LINE_CHARS = 4096

# Explicit signals, not merely the presence of a subsystem name.
ERROR = re.compile(r"\b(?:error|err|fatal|critical|exception|panic)\b", re.I)
WARNING = re.compile(r"\b(?:warn|warning)\b", re.I)
FAILURE = re.compile(
    r"\b(?:failed|failure|timeout|timed\s+out|unreachable|refused|denied|"
    r"not\s+synchroni[sz]ed|unsynchroni[sz]ed|connection\s+(?:lost|reset)|"
    r"disconnected|no\s+route|no\s+response|certificate\s+expired|"
    r"could\s+not\s+resolve|unable\s+to\s+resolve|nxdomain|servfail)\b", re.I)
# Remove unambiguous benign counters and level names in structured fields,
# without treating a line containing an unrelated success as healthy.
BENIGN = re.compile(
    r"\b(?:no\s+errors?|without\s+errors?|zero\s+errors?|0\s+(?:errors?|failures?|warnings?)|"
    r"(?:errors?|failures?|warnings?)\s*[:=]\s*0)\b", re.I)
CATEGORIES = (
    ("ntp", "Sincronización NTP / reloj", re.compile(r"\b(?:ntp|sntp|chrony|chronyd|timesyncd|clock\s+sync|time\s+sync)\b", re.I)),
    ("dns", "Resolución DNS", re.compile(r"\b(?:dns|nxdomain|servfail|getaddrinfo|name\s+resolution|nameserver|resolve\s+host)\b", re.I)),
    ("tls", "TLS / certificados", re.compile(r"\b(?:tls|ssl|certificate|certificado|x509|handshake)\b", re.I)),
    ("ocpp", "Comunicación OCPP", re.compile(r"\b(?:ocpp|websocket|bootnotification|heartbeat|getdiagnostics|uploadfailed)\b", re.I)),
    ("network", "Conectividad de red", re.compile(r"\b(?:network|ethernet|wi-?fi|wlan\d*|eth\d*|tcp|socket|connection|gateway|dhcp|routing|no\s+route|unreachable)\b", re.I)),
)
SEVERITIES = {"error": "Error", "warning": "Advertencia"}
ORDER = {"error": 0, "warning": 1}


def classify(line):
    """Return one conservative category/severity for an explicit log signal."""
    normalized = BENIGN.sub("", line[:MAX_LINE_CHARS])
    if ERROR.search(normalized):
        severity = "error"
    elif WARNING.search(normalized):
        severity = "warning"
    elif FAILURE.search(normalized):
        severity = "error"
    else:
        return None
    for key, label, pattern in CATEGORIES:
        if pattern.search(normalized):
            return key, label, severity
    return "general", "Otros errores y advertencias", severity


def decoded_prefix(raw, truncated):
    """Skip binary data and incomplete last lines; keep physical line numbers."""
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        # A byte budget can cut a multi-byte character at the very end.
        if not truncated:
            return None
        try:
            text = raw[:raw.rfind(b"\n") + 1].decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            return None
    if truncated and not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]
    return text


def analyze(entries, opener):
    """Inspect a bounded sample of text members in archive order.

    Counts describe matching lines in the sampled prefixes, not incident
    counts or the health of the charger. References never contain log text.
    """
    candidates = [entry for entry in entries if entry["text"]]
    result = dict(groups=[], eligible=len(candidates), scanned=0, skipped=0,
                  bytes=0, lines=0, matched=0, errors=0, warnings=0,
                  partial=False, unavailable=False)
    groups = {}
    attempted = 0
    for entry in candidates:
        budget = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - result["bytes"])
        if attempted >= MAX_FILES or budget <= 0:
            result["partial"] = True
            break
        attempted += 1
        try:
            with opener(entry["index"]) as stream:
                raw = stream.read(min(budget, entry["bytes"]))
        except (OSError, ValueError, RuntimeError, NotImplementedError):
            result["skipped"] += 1
            result["partial"] = True
            continue
        result["bytes"] += len(raw)
        truncated = len(raw) < entry["bytes"]
        if truncated:
            result["partial"] = True
        text = decoded_prefix(raw, truncated)
        if text is None:
            result["skipped"] += 1
            result["partial"] = True
            continue
        result["scanned"] += 1
        for number, line in enumerate(text.splitlines(), 1):
            result["lines"] += 1
            if len(line) > MAX_LINE_CHARS:
                result["partial"] = True
            found = classify(line)
            if found is None:
                continue
            key, label, severity = found
            result["matched"] += 1
            result["errors" if severity == "error" else "warnings"] += 1
            group = groups.setdefault((key, severity), {
                "category": key, "label": label, "severity": severity,
                "severity_label": SEVERITIES[severity], "count": 0, "references": []})
            group["count"] += 1
            if len(group["references"]) < MAX_REFERENCES:
                group["references"].append({
                    "member": entry["index"], "name": entry["name"], "line": number})
    result["groups"] = sorted(groups.values(), key=lambda row: (
        ORDER[row["severity"]], -row["count"], row["category"]))
    if len(candidates) != result["scanned"]:
        result["partial"] = True
    return result
