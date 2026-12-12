"""Exercise the real account form, login and charger-scoped HTTP surfaces."""
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from ocpp_reports.dashboard_login import provision
from ocpp_reports.web import create_app
from ocpp_reports.warehouse.schema import _schema
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema


class ChargerScopeHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.auth = Path(self.tmp.name)/"auth.sqlite"
        self.warehouse = Path(self.tmp.name)/"warehouse.sqlite"
        self.password = "test-password-12345"
        for user, role in [("admin-main","admin"),("operator-a","operator")]:
            provision(self.auth,user,self.password,role,"administration")
        with sqlite3.connect(self.warehouse) as db:
            _schema(db)
            ensure_collector_schema(db)
            for n,(source,cp,label) in enumerate([("004","a","Audi Cumbres"),("004","b","Audi San Pedro"),("002","a","Other location")],1):
                db.execute("insert into collector_charger_locations values (?,?,?)",(source,cp,label))
                tx=dict(id=n,charger_id=cp,connector_id=1,energy_wh=n*1000,rfid="card",active=False,state="stopped",started_at="2026-01-01T00:00:00Z",stopped_at="2026-01-01T01:00:00Z")
                connector=dict(charger_id=cp,connector_id=1,status="Available",connected=True)
                for kind,record,payload in [("transaction",str(n),tx),("connector",cp+":1",connector)]:
                    db.execute("insert into collector_latest values (?,?,?,?,?)",(source,kind,record,n,json.dumps(payload)))
        with patch.dict(os.environ, OCPP_REPORTS_AUTH_DATABASE=str(self.auth),OCPP_REPORTS_AUTH_TENANT="administration"):
            self.app=create_app(self.warehouse,timezones=("UTC",))
        self.admin=self.client("admin-main")
        self.op=self.client("operator-a")

    def client(self,user):
        c=TestClient(self.app,base_url="https://reports.example.test")
        self.addCleanup(c.close)
        r=c.post("/login",data=dict(username=user,password=self.password),headers={"origin":"https://reports.example.test"},follow_redirects=False)
        self.assertEqual(r.status_code,303,r.text)
        return c

    def select(self, keys, mode="selected", role="operator"):
        page=self.admin.get("/accounts?user=operator-a")
        self.assertEqual(page.status_code,200,page.text)
        self.assertIn("Audi Cumbres",page.text)
        csrf=re.search(r'name="csrf_token" value="([a-f0-9]+)"',page.text).group(1)
        data=dict(csrf_token=csrf,username="operator-a",role=role,active="1",charger_mode=mode,charger_key=[json.dumps(k) for k in keys])
        return self.admin.post("/accounts/update",data=data,headers={"origin":"https://reports.example.test"},follow_redirects=False)

    def test_selection_revokes_and_limits(self):
        self.assertEqual(self.op.get("/api/v1/transactions").json()["total"],3)
        self.assertEqual(self.select([["004","a"]]).status_code,303)
        self.assertEqual(self.op.get("/api/v1/transactions").status_code,403)
        op=self.client("operator-a")
        r=op.get("/api/v1/transactions")
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["total"],1)
        self.assertEqual(r.json()["items"][0]["id"],1)
        for route in ["/api/snapshot","/api/v1/connectors","/api/v1/stations","/api/v1/filters","/?tx_view=all","/rfid?rfid=card"]:
            r=op.get(route)
            self.assertEqual(r.status_code,200,route+":"+r.text[:200])
            self.assertNotIn("Audi San Pedro",r.text)
            self.assertNotIn("Other location",r.text)
        self.assertEqual(op.get("/chargers/004/a/report.csv").status_code,200)
        for route in ["/chargers/004/b/report.csv","/chargers/002/a","/transactions/004/b/2","/api/v1/transactions/002/a/3","/chargers/004/b/configuration","/api/v1/charger-event-group?source_id=004&charger_id=b&first_event_id=1"]:
            self.assertEqual(op.get(route).status_code,404,route)
        self.assertEqual(op.get("/api/v1/transactions?source_id=004&charger_id=b").json()["total"],0)

    def test_empty_and_invalid_scope(self):
        self.assertEqual(self.select([["004","missing"]]).status_code,422)
        self.assertEqual(self.select([]).status_code,303)
        op=self.client("operator-a")
        self.assertEqual(op.get("/api/v1/transactions").json()["total"],0)
        self.assertEqual(op.get("/api/v1/connectors").json()["items"],[])
        self.assertEqual(op.get("/chargers/004/a/report.csv").status_code,404)
        self.assertEqual(self.select([],mode="all").status_code,303)
        self.assertEqual(self.client("operator-a").get("/api/v1/transactions").json()["total"],3)

    def test_scoped_admin_cannot_delegate_or_read_global_data(self):
        self.assertEqual(self.select([["004","a"]],role="admin").status_code,303)
        scoped=self.client("operator-a")
        self.assertEqual(scoped.get("/api/v1/transactions").json()["total"],1)
        self.assertEqual(scoped.get("/accounts").status_code,403)
        self.assertEqual(scoped.get("/api/v1/sources").status_code,403)
        self.assertEqual(scoped.get("/api/v1/event-group?group_source=004&first_event_id=1").status_code,403)
        self.assertEqual(scoped.get("/chargers/004/a/site").status_code,403)
        self.assertEqual(scoped.get("/chargers/004/b/diagnostics").status_code,404)
        self.assertNotIn("Audi San Pedro",scoped.get("/").text)
        self.assertEqual(scoped.get("/api/snapshot").json()["sources"],[])
        self.assertEqual(self.select([],mode="all",role="admin").status_code,303)
        self.assertEqual(self.client("operator-a").get("/accounts").status_code,200)

    def test_create_and_outer_source_scope(self):
        with patch.dict(os.environ, OCPP_REPORTS_AUTH_DATABASE=str(self.auth),
                        OCPP_REPORTS_AUTH_TENANT="administration"):
            self.app=create_app(self.warehouse,allowed_source_ids=("004",),timezones=("UTC",))
        admin=self.client("admin-main")
        page=admin.get("/accounts")
        self.assertEqual(page.status_code,200)
        self.assertNotIn("Other location",page.text)
        csrf=re.search(r'name="csrf_token" value="([a-f0-9]+)"',page.text).group(1)
        fields=dict(csrf_token=csrf,username="new-operator",role="operator",
                    password=self.password,confirm_password=self.password,charger_mode="selected")
        headers={"origin":"https://reports.example.test"}
        result=admin.post("/accounts/create",data={**fields,"charger_key":json.dumps(["002","a"])},
                          headers=headers,follow_redirects=False)
        self.assertEqual(result.status_code,422)
        result=admin.post("/accounts/create",data={**fields,"charger_key":json.dumps(["004","b"])},
                          headers=headers,follow_redirects=False)
        self.assertEqual(result.status_code,303,result.text)
        new=self.client("new-operator")
        result=new.get("/api/v1/transactions")
        self.assertEqual(result.json()["total"],1)
        self.assertEqual(result.json()["items"][0]["charger_id"],"b")
        self.assertEqual(new.get("/chargers/004/a/report.csv").status_code,404)
        self.assertEqual(new.get("/api/v1/transactions?source_id=002").status_code,403)
