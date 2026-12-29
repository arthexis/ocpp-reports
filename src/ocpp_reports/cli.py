"""One-shot command interface; never starts a background scheduler."""
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import typer
from . import __version__
from .models import ReportRequest
from .mail_cli import app as mail_app
from .config import DEFAULT_CONFIG, load_config

app = typer.Typer(help="OCPP Reports operator CLI: inspect, ingest, run and deliver reports.", no_args_is_help=True)

config_history_app = typer.Typer(help="Import existing sanitized GetConfiguration history, never query chargers.")
app.add_typer(config_history_app, name="config-history")


@config_history_app.command("import")
def config_history_import(
    page_file: Path = typer.Option(..., "--page", help="CSMS --config-history -j JSON page"),
    database: Path = typer.Option(..., "--database", help="Reports warehouse SQLite"),
    apply: bool = typer.Option(False, "--apply", help="Insert immutable snapshots; default is dry-run"),
    reconcile: bool = typer.Option(False, "--reconcile", help="Append verified disclosure overlays to existing snapshots"),
) -> None:
    """Explicit bounded backfill, independent of the ordinary event cursor."""
    from .warehouse.config_history import import_history_page
    try:
        with page_file.open("r", encoding="utf-8") as stream:
            page = json.load(stream)
        count = import_history_page(database, page, apply=apply, reconcile=reconcile)
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        typer.echo(f"Configuration history import refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps({"pending" if reconcile else "scanned": count, "applied": apply}, sort_keys=True))

app.add_typer(mail_app, name="mail")
from .dashboard_accounts_cli import app as dashboard_accounts_app
app.add_typer(dashboard_accounts_app, name="accounts")
from .collector_config import app as collector_app
app.add_typer(collector_app, name="collector")
from .forwarder_config import app as forwarder_app
app.add_typer(forwarder_app, name="forwarder")
from .relay_cli import app as relay_app
app.add_typer(relay_app, name="relay")

metadata_app = typer.Typer(help="Explicit, bounded producer metadata reconciliation.", no_args_is_help=True)
app.add_typer(metadata_app, name="metadata")


@metadata_app.command("dates")
def metadata_dates(
    transaction: list[int] = typer.Option(..., "--transaction", min=1, help="Historical transaction ID; repeat for a bounded batch"),
    cp: str = typer.Option(..., "--cp", help="Exact OCPP charge point ID"),
    source: str = typer.Option(..., "--source", help="Exact Reports source identity"),
    database: Path = typer.Option(..., "--database", help="Existing local Reports warehouse SQLite"),
    backup: Path | None = typer.Option(None, "--backup", help="New private SQLite backup path; required with --apply"),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Preview by default"),
) -> None:
    """Repair completed transaction dates from stored charger event timestamps."""
    import sqlite3
    from .date_refresh import refresh
    try:
        result = refresh(database, source=source, cp=cp, transactions=transaction,
                         dry_run=dry_run, backup=backup)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        typer.echo(f"Date refresh refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, sort_keys=True))


@metadata_app.command("refresh")
def metadata_refresh(
    transaction: int = typer.Option(..., "--transaction", min=1, help="Exact historical transaction ID"),
    cp: str = typer.Option(..., "--cp", help="Exact OCPP charge point ID"),
    database: Path = typer.Option(..., "--database", help="Existing local Reports warehouse SQLite"),
    source_id: str | None = typer.Option(None, "--source-id", help="Require this CSMS source identity"),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Preview by default; --apply commits only derived SoC"),
    expect_preview: str | None = typer.Option(
        None, "--expect-preview", help="Require the SHA-256 token from a matching dry-run when applying"
    ),
) -> None:
    """Refresh only SoC metadata on an existing projected transaction; no cursor reset."""
    import sqlite3
    from .soc_refresh import refresh
    try:
        result = refresh(database, cp=cp, transaction=transaction,
                         dry_run=dry_run, expected_source=source_id,
                         expect_preview=expect_preview)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        typer.echo(f"SoC refresh refused: {exc}", err=True)
        raise typer.Exit(2) from exc
    typer.echo(json.dumps(result, sort_keys=True))


locations_app = typer.Typer(help="Collector-owned charger location labels.", no_args_is_help=True)
app.add_typer(locations_app, name="locations")


def _location_output(rows: list[dict]) -> str:
    """Readable fixed-width columns, including sources without known chargers."""
    if not rows:
        return "No matching sources or chargers."
    columns = (
        ("Source", [r["source_id"] for r in rows]),
        ("Charger", [r["charger_id"] or ("(source default)" if r.get("default") else "(not observed)") for r in rows]),
        ("Name", [r["location"] or "(unassigned)" for r in rows]),
    )
    widths = [max(len(header), *(len(str(value)) for value in values))
              for header, values in columns]
    header = "  ".join(header.ljust(width) for (header, _), width in zip(columns, widths))
    lines = [header, "  ".join("-" * width for width in widths)]
    for index in range(len(rows)):
        lines.append("  ".join(str(values[index]).ljust(width)
                               for (_, values), width in zip(columns, widths)))
    return "\n".join(lines)


def _location_sqlite_error(operation: str, exc: Exception) -> None:
    """Explain common collector SQLite access failures without relaxing permissions."""
    import sqlite3

    if isinstance(exc, sqlite3.OperationalError):
        detail = str(exc).lower()
        if any(s in detail for s in ("readonly", "read-only", "unable to open database file", "permission denied")):
            reason = ("Collector warehouse is not writable by this user. "
                      "Run the command as the ocpp-reports service account "
                      "or ask an administrator to grant the correct access.")
        elif "locked" in detail or "busy" in detail:
            reason = "Collector warehouse is busy/locked; retry after the active writer finishes."
        else:
            reason = f"Collector SQLite operational error: {exc}"
    else:
        reason = f"{type(exc).__name__}"
    typer.echo(f"Location {operation} refused: {reason}", err=True)
    raise typer.Exit(2)


@app.command("lineage")
def lineage(
    database: Path | None = typer.Option(None, "--database"),
    charger: str | None = typer.Option(None, "--charger"),
    current: str | None = typer.Option(None, "--current"),
    archived: list[str] = typer.Option([], "--historical"),
    remove: bool = typer.Option(False, "--remove"),
    apply: bool = typer.Option(False, "--apply"),
) -> None:
    """List or preview charger handovers. Only --apply changes presentation metadata."""
    from .charger_locations import collector_database
    from .charger_lineage import manage
    try:
        result = manage(collector_database(database), charger, current, archived,
                        remove=remove, apply=apply)
        typer.echo(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, sqlite3.Error) as exc:
        typer.echo(f"Charger handover refused: {exc}", err=True)
        raise typer.Exit(2) from exc


@locations_app.command("list")
def locations_list(
    database: Path | None = typer.Option(None, "--database", help="Override installed collector warehouse"),
    source: str | None = typer.Option(None, "--source"),
    set_only: bool = typer.Option(False, "--set", help="Show assigned names only"),
    unset_only: bool = typer.Option(False, "--unset", help="Show unassigned sources and chargers only"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    from .charger_locations import collector_database, list_inventory
    if set_only and unset_only:
        typer.echo("Choose either --set or --unset", err=True)
        raise typer.Exit(2)
    try:
        rows = list_inventory(collector_database(database), source=source,
                              assigned=True if set_only else False if unset_only else None)
        typer.echo(json.dumps(rows, ensure_ascii=False) if json_output else _location_output(rows))
    except ValueError as exc:
        typer.echo(f"Location lookup refused: {exc}", err=True)
        raise typer.Exit(2)
    except (OSError, sqlite3.Error) as exc:
        _location_sqlite_error("lookup", exc)


@locations_app.command("set")
def locations_set(
    database: Path | None = typer.Option(None, "--database", help="Override installed collector warehouse"),
    source: str | None = typer.Option(None, "--source", help="Infer if charger is unambiguous"),
    charger: str | None = typer.Option(None, "--charger", help="Infer if source has one charger"),
    name: str = typer.Option(..., "--name", help="Human-readable location name"),
    source_default: bool = typer.Option(False, "--default", help="Explicit source-wide default; no charger evidence required"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    from .charger_locations import collector_database, manage, manage_default
    try:
        if source_default:
            if source is None or charger is not None:
                raise ValueError("--default requires --source and forbids --charger")
            result = manage_default(collector_database(database), "set", source=source, location=name)
        else:
            result = manage(collector_database(database), "set", source=source,
                            charger=charger, location=name)
        typer.echo(json.dumps(result, ensure_ascii=False) if json_output else
                   f"Named {result['source_id']} / {result['charger_id'] or '(source default)'}: {result['location']}")
    except ValueError as exc:
        typer.echo(f"Location assignment refused: {exc}", err=True)
        raise typer.Exit(2)
    except (OSError, __import__("sqlite3").Error) as exc:
        _location_sqlite_error("assignment", exc)


@locations_app.command("remove")
def locations_remove(
    database: Path | None = typer.Option(None, "--database", help="Override installed collector warehouse"),
    source: str | None = typer.Option(None, "--source", help="Infer if charger is unambiguous"),
    charger: str | None = typer.Option(None, "--charger", help="Infer if source has one charger"),
    source_default: bool = typer.Option(False, "--default", help="Remove only the source-wide default"),
    json_output: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    from .charger_locations import collector_database, manage, manage_default
    try:
        if source_default:
            if source is None or charger is not None:
                raise ValueError("--default requires --source and forbids --charger")
            result = manage_default(collector_database(database), "remove", source=source)
        else:
            result = manage(collector_database(database), "remove", source=source, charger=charger)
        typer.echo(json.dumps(result, ensure_ascii=False) if json_output else
                   f"Cleared name for {result['source_id']} / {result['charger_id'] or '(source default)'} "
                   "(dashboard falls back to source ID).")
    except ValueError as exc:
        typer.echo(f"Location removal refused: {exc}", err=True)
        raise typer.Exit(2)
    except (OSError, __import__("sqlite3").Error) as exc:
        _location_sqlite_error("removal", exc)


# Commands are explicit one-shot operations; invoking the root never ingests or sends.

@app.command("config")
def config_command(
    show: bool = typer.Option(False, "--show", help="Show non-secret configuration"),
    check: bool = typer.Option(False, "--check", help="Validate configuration without editing"),
) -> None:
    """Edit the system-wide TOML configuration with nano."""
    import os
    import subprocess
    from .config import mail_settings
    if show and check:
        raise typer.BadParameter("Choose --show or --check")
    if not show and not check:
        if not __import__("sys").stdin.isatty():
            typer.echo("Configuration editing requires an interactive terminal", err=True)
            raise typer.Exit(2)
        command = ["nano", str(DEFAULT_CONFIG)] if os.access(DEFAULT_CONFIG, os.W_OK) else ["sudo", "-e", str(DEFAULT_CONFIG)]
        environment = dict(os.environ)
        if command[0] == "sudo":
            environment["SUDO_EDITOR"] = "nano"
        try:
            completed = subprocess.run(command, env=environment, check=False)
        except OSError as exc:
            typer.echo(f"Cannot launch editor: {exc}", err=True)
            raise typer.Exit(2)
        if completed.returncode:
            raise typer.Exit(completed.returncode)
    try:
        document = load_config()
        mail_settings()
    except (OSError, ValueError) as exc:
        typer.echo(f"Configuration invalid: {exc}", err=True)
        raise typer.Exit(2)
    if show:
        safe = {key: value for key, value in document.items() if key != "mail"}
        safe["mail"] = {key: value for key, value in document.get("mail", {}).items() if key not in {"password", "secret", "token"}}
        typer.echo(json.dumps(safe, indent=2, sort_keys=True))
    else:
        typer.echo(f"Configuration valid: {DEFAULT_CONFIG}")


@app.command()
def status(json_output: bool = typer.Option(False, "-j", "--json", help="Machine-readable output")) -> None:
    from .diagnostics import inspect_status
    result = inspect_status()
    result["version"] = __version__
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True))
    else:
        typer.echo(f"ocpp-reports {__version__}: {result['state']} (offline)")
        typer.echo(f"Config: {result['config']['state']}")
        typer.echo(f"Warehouse: {result['warehouse']['state']}")
        for source in result['warehouse']['sources']:
            typer.echo(f"  {source['source_id']}: cursor={source['cursor']}, last_ingested_at={source['last_ingested_at'] or 'never'}")

@app.command()
def ingest(
    source: Path | None = typer.Option(None, exists=True, dir_okay=False, readable=True,
                                help="One local CSMS export/v1 JSON page"),
    database: Path = typer.Option(..., "--database", help="Reports-owned SQLite destination"),
    json_output: bool = typer.Option(False, "-j", "--json"),
    follow: bool = typer.Option(False, "--follow", help="Continuously sync local CSMS"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Local CSMS evidence directory"),
    interval: float = typer.Option(5.0, "--interval", help="Follow polling interval in seconds"),
    active_csms: bool = typer.Option(False, "--active-csms", help="Use the active CSMS service Python producer"),
) -> None:
    """Import one export page or continuously follow local CSMS evidence."""
    from .ingest import ingest_page, load_page
    try:
        if follow:
            if source is not None or data_dir is None:
                raise ValueError("--follow requires --data-dir and does not accept --source")
            from .follow import follow as run_follow
            if active_csms:
                from .active_csms import active_csms_export
                run_follow(database, data_dir, interval=interval, producer=active_csms_export)
            else:
                run_follow(database, data_dir, interval=interval)
            return
        if data_dir is not None or source is None:
            raise ValueError("One-shot ingest requires --source; --data-dir requires --follow")
        if source.resolve() == database.resolve():
            raise ValueError("Source and destination must differ")
        if database.exists() and database.is_dir():
            raise ValueError("Database destination must be a file")
        page = load_page(source)
        database.parent.mkdir(parents=True, exist_ok=True)
        cursor = ingest_page(database, page)
        result = {"source_id": page["data"]["source_id"], "cursor": cursor,
                  "database": str(database)}
        typer.echo(json.dumps(result, sort_keys=True) if json_output
                   else f"Ingested {result['source_id']} through event {cursor}")
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        typer.echo(f"Ingest refused: {exc}", err=True)
        raise typer.Exit(2)


@app.command()
def check(
    since: str = typer.Option(..., help="Inclusive ISO timestamp with offset"),
    until: str = typer.Option(..., help="Exclusive ISO timestamp with offset"),
    timezone: str = typer.Option("UTC", help="IANA timezone name"),
    json_output: bool = typer.Option(False, "-j", "--json"),
) -> None:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(timezone)
        request = ReportRequest(since=datetime.fromisoformat(since.replace("Z", "+00:00")), until=datetime.fromisoformat(until.replace("Z", "+00:00")), timezone=timezone)
        request.validate_period()
    except (ValueError, ZoneInfoNotFoundError) as exc:
        typer.echo(f"Invalid reporting period: {exc}", err=True)
        raise typer.Exit(2)
    payload = {"valid": True, "since": request.since.isoformat(), "until": request.until.isoformat(), "timezone": timezone}
    typer.echo(json.dumps(payload, sort_keys=True) if json_output else "Configuration valid")

@app.command()
def generate(
    source: Path = typer.Option(..., exists=True, file_okay=True, dir_okay=True, readable=True, help="CSMS export location"),
    output: Path = typer.Option(..., help="Reports-owned destination"),
    since: str = typer.Option(...),
    until: str = typer.Option(...),
    timezone: str = typer.Option("UTC"),
    json_output: bool = typer.Option(False, "-j", "--json"),
    format: str = typer.Option("json", "--format", help="json or csv"),
    source_id: str | None = typer.Option(None, "--source-id", help="CSMS source identity for Reports SQLite"),
    profile: str | None = typer.Option(None, "--profile", help="CSV layout profile: vendor"),
    locations: Path | None = typer.Option(None, "--locations", help="JSON map of charger ID to location"),
) -> None:
    """Generate a report from CSMS export JSON or Reports-owned SQLite."""
    from .reporting import build_report, build_report_from_database, render
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(timezone)
        if profile is not None and (profile != "vendor" or format != "csv"):
            raise ValueError("--profile vendor requires --format csv")
        if locations is not None and profile != "vendor":
            raise ValueError("--locations requires --profile vendor")
        if format not in {"json", "csv"}:
            raise ValueError("format must be json or csv")
        start = datetime.fromisoformat(since.replace("Z", "+00:00"))
        end = datetime.fromisoformat(until.replace("Z", "+00:00"))
        if source.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
            report = build_report_from_database(source, start, end, timezone, source_id=source_id)
        else:
            if source_id is not None:
                raise ValueError("--source-id is only supported for Reports SQLite")
            report = build_report(source, start, end, timezone)
        if output.resolve() == source.resolve() or (source.is_dir() and source.resolve() in output.resolve().parents):
            raise ValueError("Output must not overwrite or reside inside the source")
        if output.exists():
            raise ValueError("Output already exists; use a new revision path")
        output.parent.mkdir(parents=True, exist_ok=True)
        location_map = json.loads(locations.read_text(encoding="utf-8")) if locations else None
        if location_map is not None and (not isinstance(location_map, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in location_map.items())):
            raise ValueError("--locations must be a JSON object mapping charger IDs to location names")
        output.write_text(render(report, format, profile=profile, locations=location_map), encoding="utf-8")
        typer.echo(json.dumps({"output": str(output), "revision": report["revision"]}) if json_output else f"Generated {output}")
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        typer.echo(f"Report generation failed: {exc}", err=True)
        raise typer.Exit(2)


@app.command("run")
def run(
    source: Path | None = typer.Option(None, exists=True, file_okay=True, dir_okay=True, readable=True, help="Explicit offline source; omit to synchronize local CSMS"),
    period: str = typer.Option("previous-day", help="previous-day, previous-week, previous-month, current-month"),
    since: str | None = typer.Option(None, help="Explicit inclusive ISO timestamp with offset"),
    until: str | None = typer.Option(None, help="Explicit exclusive ISO timestamp with offset"),
    timezone: str | None = typer.Option(None, help="IANA reporting timezone; defaults by profile"),
    output: Path | None = typer.Option(None, help="Write rendered text to a new file"),
    send: bool = typer.Option(False, "--send", help="Queue and attempt SMTP delivery"),
    format: str = typer.Option("auto", "--format", help="Output format: auto, text, json or csv"),
    source_id: str | None = typer.Option(None, "--source-id"),
    profile: str | None = typer.Option(None, "--profile"),
    locations: Path | None = typer.Option(None, "--locations"),
    json_output: bool = typer.Option(False, "-j", "--json"),
) -> None:
    """Run one configured reporting period; optionally save or deliver the result."""
    from .reporting import build_report, build_report_from_database, render
    from .schedule import previous_period, current_month
    from datetime import timezone as utc_timezone
    from .scheduled_run import prepare_scheduled_report
    from .mail_cli import db_path, operator_address, send as send_mail
    from .outbox import Outbox
    from zoneinfo import ZoneInfo
    try:
        if format not in ("auto", "text", "json", "csv"):
            raise ValueError("Format must be auto, text, json or csv")
        if format == "auto":
            format = output.suffix.lower().lstrip(".") if output is not None and output.suffix.lower() in {".csv", ".json"} else "text"
        if format != "text" and send:
            raise ValueError("--send requires text")
        if (since is None) != (until is None):
            raise ValueError("Both --since and --until are required together")
        if since is not None and period != "previous-day":
            raise ValueError("Do not combine explicit bounds with --period")
        cadence = {"previous-day": "daily", "previous-week": "weekly", "previous-month": "monthly"}.get(period)
        if cadence is None and period != "current-month":
            raise ValueError("Invalid --period")
        timezone = timezone or ("America/Monterrey" if profile == "vendor" else "UTC")
        ZoneInfo(timezone)
        parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
        start = parse(since) if since is not None else None
        end = parse(until) if until is not None else None
        if start is None:
            now = datetime.now(utc_timezone.utc)
            start, end = (current_month(now, zone=timezone) if period == "current-month"
                          else previous_period(now, cadence=cadence, zone=timezone))
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("Expected ordered timezone-aware reporting bounds")
        if profile is not None and (profile != "vendor" or format != "csv"):
            raise ValueError("--profile vendor requires --format csv")
        if locations is not None and profile != "vendor":
            raise ValueError("--locations requires --profile vendor")
        if source is None:
            from .active_csms import discover_active_csms, active_csms_export
            from .follow import follow
            import os
            data_dir, _ = discover_active_csms()
            source = Path(os.environ.get("OCPP_REPORTS_DATABASE", "/var/lib/ocpp-reports/reports.sqlite3"))
            follow(source, data_dir, once=True, producer=active_csms_export)
            import sqlite3
            with sqlite3.connect(f"file:{source.resolve()}?mode=ro", uri=True) as connection:
                identities = [row[0] for row in connection.execute("SELECT source_id FROM sources")]
            if len(identities) != 1:
                raise ValueError("Automatic reporting requires exactly one local CSMS source")
            if source_id is not None and source_id != identities[0]:
                raise ValueError("Requested source does not match local CSMS")
            source_id = identities[0]
        if output is not None and (output.resolve() == source.resolve() or
                (source.is_dir() and source.resolve() in output.resolve().parents)):
            raise ValueError("Output must not overwrite or reside inside the source")
        if output is not None and output.exists():
            raise ValueError("Output already exists; use a new revision path")
        document = None
        if source.is_file() and source.suffix.lower() == ".json":
            candidate = json.loads(source.read_text(encoding="utf-8"))
            if isinstance(candidate, dict) and candidate.get("schema") == "ocpp-reports/summary/v1":
                document = candidate
        if document is None:
            if source.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
                document = build_report_from_database(source, start, end, timezone, source_id=source_id)
            else:
                if source_id is not None:
                    raise ValueError("--source-id is only valid for Reports SQLite")
                document = build_report(source, start, end, timezone)
        elif source_id is not None:
            raise ValueError("--source-id is only valid for Reports SQLite")
        if format in {"json", "csv"}:
            period_info = document.get("period")
            if not isinstance(period_info, dict) or parse(period_info["since"]) != start or parse(period_info["until"]) != end:
                raise ValueError("Report period does not match requested interval")
            location_map = json.loads(locations.read_text(encoding="utf-8")) if locations else None
            if location_map is not None and (not isinstance(location_map, dict) or
                    not all(isinstance(k, str) and isinstance(v, str) for k, v in location_map.items())):
                raise ValueError("--locations must map charger IDs to location names")
            rendered = render(document, format, profile=profile, locations=location_map)
            if output is None:
                typer.echo(rendered, nl=False)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("x", encoding="utf-8") as stream:
                    stream.write(rendered)
                typer.echo(json.dumps({"output": str(output), "revision": document["revision"]}) if json_output else f"Written {output}")
            return
        if locations is not None:
            raise ValueError("--locations requires CSV format")
        if not send:
            from .rendering import render_report
            rendered = render_report(document, "text")
            if output is None:
                typer.echo(rendered, nl=False)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("x", encoding="utf-8") as stream:
                    stream.write(rendered)
                typer.echo(f"Written {output}")
            return
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
        if document.get("summary", {}).get("completeness") != "complete" or document.get("summary", {}).get("missing_energy_transactions") != 0:
            raise ValueError("Refusing to schedule incomplete or provisional report")
        result = prepare_scheduled_report(source=source, document=document, outbox=Outbox(db_path()),
            operator=operator_address() if send else "operator@localhost",
            cadence=cadence, zone=timezone, since=start, until=end,
            output=output, queue=send, format=format)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, json.JSONDecodeError) as exc:
        typer.echo(f"Report run refused: {exc}", err=True)
        raise typer.Exit(2)
    if send:
        if result.startswith("EXISTS:"):
            typer.echo(f"Already recorded for this period: {result[7:]}; no automatic retry")
            return
        typer.echo(f"Queued {result}")
        send_mail(key=result)
    elif output is not None:
        typer.echo(f"Written {output}")


@app.command("benchmark")
def benchmark_command(
    database: Path | None = typer.Option(None, "--database", help="Override installed collector warehouse"),
    iterations: int = typer.Option(100, "--iterations", min=1, max=10000, help="Measured requests per scenario"),
    warmup: int = typer.Option(5, "--warmup", min=0, max=1000, help="Unmeasured requests per scenario"),
    output: Path | None = typer.Option(None, "--output", help="Write JSON to a new file (never overwrite)"),
    json_output: bool = typer.Option(False, "--json", help="Print JSON instead of a summary"),
) -> None:
    """Benchmark read-only dashboard routes locally without running an HTTP server."""
    from .charger_locations import collector_database
    from .dashboard_benchmark import benchmark, write_result

    try:
        path = collector_database(database)
        result = benchmark(path, iterations=iterations, warmup=warmup)
        if output is not None:
            write_result(result, output)
    except (ValueError, FileNotFoundError, OSError, RuntimeError, __import__("sqlite3").Error) as exc:
        typer.echo(f"Benchmark failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        typer.echo(f"Dashboard benchmark (read-only): {path}")
        typer.echo(f"Iterations: {iterations} | Warmup: {warmup}")
        typer.echo(f"{'Scenario':<25} {'p50 ms':>9} {'p95 ms':>9} {'p99 ms':>9} {'max ms':>9}")
        for name, stats in result["scenarios"].items():
            typer.echo(f"{name:<25} {stats['p50_ms']:>9.2f} {stats['p95_ms']:>9.2f} "
                       f"{stats['p99_ms']:>9.2f} {stats['max_ms']:>9.2f}")
        if output is not None:
            typer.echo(f"Saved: {output}")


@app.command("serve")
def serve(
    database: Path | None = typer.Option(None, "--database", help="Override installed collector warehouse"),
    host: str = typer.Option("127.0.0.1", "--host", help="Local bind address"),
    port: int = typer.Option(8080, "--port", min=1, max=65535),
    source_ids: list[str] | None = typer.Option(None, "--source-id", help="Allowed source; repeat for each source. Omit for all sources"),
    title: str = typer.Option("OCPP Reports", "--title", help="Dashboard title"),
    brand_image_url: str | None = typer.Option(None, "--brand-image-url", help="Optional /assets/ image or HTTPS logo URL"),
    timezone: list[str] | None = typer.Option(None, "--timezone", help="Allowed IANA timezone; repeat to offer choices"),
    csv_profile: str = typer.Option("vendor", "--csv-profile", help="Charger CSV profile: vendor or vendor-csv"),
    update: bool = typer.Option(False, "--update", help="Save timezone choices and restart an installed dashboard"),
    instance: str = typer.Option("dashboard", "--instance", help="Installed dashboard name (for --update)"),
    timezone_config: Path | None = typer.Option(None, "--timezone-file", help="Installed per-instance timezone configuration"),
) -> None:
    """Serve dashboard, or update timezones on an existing installed instance."""
    if update:
        from .dashboard_timezones import update_timezones
        if timezone_config is not None or database is not None or source_ids is not None or brand_image_url is not None or title != "OCPP Reports" or host != "127.0.0.1" or port != 8080 or csv_profile != "vendor":
            typer.echo("--update accepts only --timezone and optional --instance", err=True)
            raise typer.Exit(2)
        try:
            typer.echo(update_timezones(instance, tuple(timezone or ())))
        except (OSError, ValueError, PermissionError, RuntimeError) as exc:
            typer.echo(f"Dashboard update failed: {exc}", err=True)
            raise typer.Exit(2) from exc
        return
    if instance != "dashboard":
        typer.echo("--instance is only valid with --update", err=True)
        raise typer.Exit(2)
    if host not in {"127.0.0.1", "::1", "localhost"}:
        typer.echo("Refusing non-loopback bind; use an authenticated HTTPS reverse proxy", err=True)
        raise typer.Exit(2)
    import os
    from .charger_locations import collector_database, DEFAULT_COLLECTOR_DATABASE
    path = Path(database) if database is not None else Path(
        os.environ.get("OCPP_REPORTS_DATABASE", str(DEFAULT_COLLECTOR_DATABASE))
    )
    try:
        path = path.expanduser().resolve()
        # Dashboard availability is independent of the collector's readiness.
        # Missing storage is served as HTTP 503, never created or migrated here.
        # A present inferred DB must still be verified to be collector-owned.
        warehouse = collector_database(database) if path.exists() else path
    except (OSError, ValueError, __import__("sqlite3").Error) as exc:
        typer.echo(f"Dashboard warehouse unavailable: {exc}", err=True)
        raise typer.Exit(2) from exc
    import uvicorn
    from .web import create_app
    from .dashboard_timezones import configured_timezones
    try:
        zones = (configured_timezones(timezone_config, tuple(timezone or ("UTC",)))
                 if timezone_config is not None else tuple(timezone or ("UTC",)))
    except (OSError, ValueError) as exc:
        typer.echo(f"Dashboard timezone configuration invalid: {exc}", err=True)
        raise typer.Exit(2) from exc
    uvicorn.run(create_app(warehouse, allowed_source_ids=tuple(source_ids) if source_ids is not None else None,
                           title=title, timezones=zones, brand_image_url=brand_image_url,
                           csv_profile=csv_profile), host=host, port=port)


@app.command("forward")
def forward_command(
    database: Path = typer.Option(..., "--database", help="Local Reports warehouse"),
    state: Path = typer.Option(..., "--state", help="Forwarder cursor SQLite file"),
    source_id: str | None = typer.Option(None, "--source-id", help="Authorized satellite source"),
    endpoint: str | None = typer.Option(None, "--endpoint", help="Collector HTTPS replication endpoint"),
    token_file: Path | None = typer.Option(None, "--token-file", help="Legacy token file"),
    config: Path | None = typer.Option(None, "--config", help="Forwarder TOML"),
    interval: float = typer.Option(2.0, "--interval", help="Seconds between idle polls"),
    limit: int = typer.Option(500, "--limit", min=1, max=500),
    once: bool = typer.Option(False, "--once", help="Drain available changes and exit"),
) -> None:
    """Forward local changefeed with durable acknowledgements; no silent retries."""
    from .forwarder import forward
    try:
        if config is not None:
            if token_file is not None or source_id is not None or endpoint is not None:
                raise ValueError("Do not mix --config with legacy forwarder flags")
            from .forwarder_config import load_forwarder_config
            settings = load_forwarder_config(config)
            source_id, endpoint, token = settings["source_id"], settings["endpoint"], settings["token"]
        elif token_file is not None and source_id is not None and endpoint is not None:
            token = token_file.read_text(encoding="utf-8").strip()
        else:
            raise ValueError("Provide --config or all legacy forwarder flags")
        forward(database, state, source_id, endpoint, token,
                interval=interval, limit=limit, once=once)
    except (OSError, ValueError) as exc:
        typer.echo(f"Forward refused: {exc}", err=True)
        raise typer.Exit(2)


@app.command("collect")
def collect_command(
    database: Path = typer.Option(..., "--database"),
    credentials_file: Path = typer.Option(..., "--credentials-file"),
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8081, "--port", min=1, max=65535),
) -> None:
    """Run the authenticated collector on loopback behind HTTPS reverse proxy."""
    from .collector_server import serve_collector
    try:
        serve_collector(database, credentials_file, host, port)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        typer.echo(f"Collector refused: {exc}", err=True)
        raise typer.Exit(2)


if __name__ == "__main__":
    app()

# Explicit Reports-owned diagnostic publication. No CSMS download command remains.
diagnose_app = typer.Typer(help="Manage centralized diagnostic archives.", no_args_is_help=True)
app.add_typer(diagnose_app, name="diagnose")

@diagnose_app.command("capability", hidden=True)
def diagnostic_capability_helper():
    """Private pipe protocol for the authorized CSMS operator."""
    from .diagnostic_client import run
    raise typer.Exit(run())


def _resolve_diagnostic_cp(cp: str | None, root: Path) -> str:
    """Infer only an unambiguous charger, from Reports inventory or local CSMS records."""
    if cp:
        return cp
    from .diagnostic_archive import inventory, CP
    names = {item["cp"] for item in inventory(root)}
    if not names:
        try:
            from .active_csms import discover_active_csms
            data_dir, _ = discover_active_csms()
            for record in (data_dir / "diagnostics-requests").glob("*.json"):
                try:
                    entry = json.loads(record.read_text(encoding="utf-8"))
                    name = entry.get("charger")
                    if isinstance(name, str) and CP.fullmatch(name):
                        names.add(name)
                except (OSError, ValueError):
                    continue
        except (OSError, RuntimeError, ValueError):
            pass
    if len(names) != 1:
        raise ValueError("Specify --cp unless exactly one charger is identifiable")
    return next(iter(names))


@diagnose_app.command("serve")
def diagnose_serve(cp: str | None = typer.Option(None, "--cp"),
                   source: str | None = typer.Option(None, "--source"),
                   status: bool = typer.Option(False, "--status"),
                   revoke: bool = typer.Option(False, "--revoke")) -> None:
    from .diagnostic_archive import DEFAULT_ARCHIVE, inventory, publish, revoke as revoke_access
    try:
        if status and revoke:
            raise ValueError("--status and --revoke are mutually exclusive")
        cp = _resolve_diagnostic_cp(cp, DEFAULT_ARCHIVE)
        if status:
            typer.echo(json.dumps({"cp": cp, "files": len(inventory(DEFAULT_ARCHIVE, source, cp))}))
            return
        if revoke:
            revoke_access(cp)
            typer.echo("Diagnostic access revoked")
            return
        result = publish(DEFAULT_ARCHIVE, cp, source)
        typer.echo(f"Username: {result['username']}\nPassword: {result['password']}\nFiles: {result['files']}")
    except (ValueError, OSError, PermissionError) as exc:
        typer.echo(f"Diagnostic publication unavailable: {exc}", err=True)
        if "No collected diagnostics" in str(exc):
            typer.echo("Import local CSMS archives with: sudo ocpp-reports diagnose import-local --source HOSTNAME; or verify satellite forwarding to the Collector.", err=True)
        raise typer.Exit(2)


@diagnose_app.command("forward")
def diagnose_forward(
    source: str = typer.Option(..., "--source"),
    endpoint: str = typer.Option(..., "--endpoint"),
    token_file: Path = typer.Option(..., "--token-file"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    uploads_root: Path = typer.Option(Path("/var/lib/ocpp-csms/diagnostics"), "--uploads-root"),
    state: Path = typer.Option(Path("/var/lib/ocpp-reports/diagnostic-forwarding"), "--state"),
) -> None:
    """Synchronize attributed local archives in a bounded, retryable one-shot run."""
    from .diagnostic_archive import forward_archives
    from .active_csms import discover_active_csms
    try:
        if data_dir is None:
            data_dir, _ = discover_active_csms()
        token = token_file.read_text(encoding="utf-8").strip()
        destination = endpoint.removesuffix("/api/replication") + "/api/diagnostics"
        count = forward_archives(Path(data_dir), uploads_root, state, destination, source, token)
        typer.echo(f"Forwarded {count} diagnostic archives")
    except (ValueError, OSError) as exc:
        typer.echo(f"Diagnostic forwarding unavailable: {type(exc).__name__}", err=True)
        raise typer.Exit(2)


@diagnose_app.command("import-local")
def diagnose_import_local(
    source: str = typer.Option(..., "--source", help="Stable identity for this Watchtower's local CSMS"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    uploads_root: Path = typer.Option(Path("/var/lib/ocpp-csms/diagnostics"), "--uploads-root"),
    refresh_published_pages: bool = typer.Option(False, "--refresh-published", help="Update active download pages without rotating credentials (requires root)"),
) -> None:
    """Copy existing and newly received local charger diagnostics without HTTP."""
    from .active_csms import discover_active_csms
    from .diagnostic_archive import DEFAULT_ARCHIVE, archive_writer, import_local, refresh_published
    try:
        if data_dir is None:
            data_dir, _ = discover_active_csms()
        with archive_writer(DEFAULT_ARCHIVE):
            count = import_local(DEFAULT_ARCHIVE, Path(data_dir), uploads_root, source)
            if refresh_published_pages:
                refreshed = refresh_published(DEFAULT_ARCHIVE)
                typer.echo(f"Refreshed {refreshed} published diagnostic pages")
        typer.echo(f"Imported {count} local diagnostic archives")
    except (OSError, ValueError, RuntimeError) as exc:
        typer.echo(f"Local diagnostics import failed: {exc}", err=True)
        raise typer.Exit(2)


@app.command("lcd-hook")
def lcd_hook_command(
    database: Path = typer.Option(Path("/var/lib/ocpp-reports/warehouse.sqlite"), "--database"),
    state: Path = typer.Option(Path("/var/lib/ocpp-reports/lcd-hook-state.json"), "--state"),
    lcd: str = typer.Option("lcd", "--lcd"),
    sound: str = typer.Option("sound", "--sound"),
    interval: int = typer.Option(30, "--interval", min=10, max=300),
    once: bool = typer.Option(False, "--once"),
) -> None:
    """Publish bounded charging status frames through the authenticated LCD route."""
    from .lcd_hook import run_worker
    run_worker(database, state, lcd=lcd, sound=sound, interval=interval, once=once)


@app.command("history")
def historical_archive(
    database: Path = typer.Option(...),
    stage: Path = typer.Option(...),
    source_id: str = typer.Option(...),
    charge_point_id: str = typer.Option(...),
    sha256: str = typer.Option(...),
    action: str = "preview",
    preview: str = "",
):
    """Verify staged IOCharger evidence. Write only with import/rollback and preview digest."""
    from .history import run
    try:
        result = run(database, stage, source_id, charge_point_id, sha256, action, preview)
    except Exception:
        typer.echo("History operation refused", err=True)
        raise typer.Exit(2)
    typer.echo(json.dumps(result))
    if not result["valid"]:
        raise typer.Exit(2)


@app.command("history-mcp")
def history_mcp(database: Path = typer.Option(...), stage: Path = typer.Option(...),
                enable_execute: bool = False):
    """Serve a private stdio history catalog pinned to one collector and staging directory."""
    from .history_mcp import serve
    serve(database, stage, enable_execute)
