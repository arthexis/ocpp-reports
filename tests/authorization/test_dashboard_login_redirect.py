import html
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ocpp_reports.dashboard_login import attach_login, provision

ORIGIN = "https://reports.example.test"
PASSWORD = "long-test-password"
PAGES = ["/", "/?tab=transactions&charger=a%20b", "/rfid", "/accounts",
         "/chargers/a/b", "/chargers/a/b/configuration", "/chargers/a/b/configuration?download=false", "/chargers/a/b/site",
         "/chargers/a/b/diagnostics", "/chargers/a/b/diagnostics/" + "a"*64,
         "/connectors/a/b/1", "/transactions/a/b/123",
         "/chargers/a/b%20c?filter=%22x%22&filter=2", "/change-password"]


@pytest.fixture
def session(tmp_path):
    db = tmp_path / "auth.sqlite"
    provision(db, "admin", PASSWORD, "admin", "a")
    provision(db, "operator", PASSWORD, "operator", "a")
    app = FastAPI()
    app.add_api_route("/chargers/a/b", lambda: {"ok": True}, methods=["GET"])
    attach_login(app, path=db, tenant="a")
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, db


def login(client, target="/", password=PASSWORD, username="admin"):
    return client.post("/login", data={"username": username, "password": password,
                       "next": target}, headers={"origin": ORIGIN}, follow_redirects=False)


def hidden(response):
    assert response.headers["cache-control"] == "no-store"
    return html.unescape(re.search(r'name="next" value="([^"]*)"', response.text)[1])


@pytest.mark.parametrize("target", PAGES)
def test_guest_navigation(session, target):
    client, _ = session
    response = client.get(target, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["cache-control"] == "no-store"
    location = response.headers["location"]
    assert urlsplit(location).path == "/login"
    assert parse_qs(urlsplit(location).query).get("next", ["/"])[0] == target
    assert hidden(client.get(location)) == target
    assert login(client, target).headers["location"] == target


@pytest.mark.parametrize("mode", ["expired", "revoked"])
def test_reauthentication(session, mode):
    client, db = session
    login(client)
    target = "/chargers/a/b?tab=events&day=2026-12-13"
    assert client.get(target).status_code == 200
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE dashboard_sessions SET expires=0" if mode == "expired"
                           else "DELETE FROM dashboard_sessions")
    assert hidden(client.get(target)) == target
    for _ in range(5):
        failure = login(client, target, password="wrong")
        assert failure.status_code == 401
        assert hidden(failure) == target
    locked = login(client, target)
    assert locked.status_code == 429 and hidden(locked) == target
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM dashboard_login_attempts")
    response = login(client, target)
    assert response.headers["location"] == target
    assert client.get(response.headers["location"]).status_code == 200


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/", "/%2fevil.example/",
    "/%5cevil.example/", "/chargers/a/%2e%2e", "/chargers/a/b#fragment",
    "/login", "/logout", "/api/snapshot", "/unknown", "/chargers/a/b/configuration?download=1", "/chargers/a/b%0d%0a",
    "/chargers/a/b?x=\r\nLocation:https://evil.example"])
def test_unsafe_target(session, target):
    client, _ = session
    assert hidden(client.get("/login", params={"next": target})) == "/"
    assert login(client, target).headers["location"] == "/"


def test_non_navigation_and_permission_denial(session):
    client, _ = session
    for path in ("/api/snapshot", "/assets/brand.png", "/chargers/a/b/report.csv",
                 "/transactions/a/b/123/report.csv", "/chargers/a/b/configuration?download=1",
                 "/chargers/a/b/configuration?download=true", "/unclassified"):
        assert client.get(path, follow_redirects=False).status_code == 403
    assert client.post("/accounts/create", follow_redirects=False).status_code == 403
    assert login(client, "/accounts", username="operator").headers["location"] == "/accounts"
    assert client.get("/accounts", follow_redirects=False).status_code == 403
