import sqlite3
import unittest

from ocpp_reports.dashboard_charger_scope import (
    can_view, decode_scope, encode_scope, initialize_scope, intersect_scope,
    normalize_scope, scope_predicate, validate_delegation,
)


class ChargerScopeTests(unittest.TestCase):
    def test_legacy_and_empty_distinct(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("create table dashboard_users(user_id text primary key)")
            db.execute("insert into dashboard_users values ('existing')")
            initialize_scope(db)
            initialize_scope(db)
            self.assertIsNone(db.execute("select charger_scope_json from dashboard_users").fetchone()[0])
        self.assertIsNone(decode_scope(None))
        self.assertEqual(decode_scope("[]"), frozenset())
        self.assertFalse(can_view(frozenset(), "s", "c"))

    def test_identity_and_outer_boundary(self):
        scope = normalize_scope([["004", "c"], ["004", "c"]])
        self.assertEqual(decode_scope(encode_scope(scope)), scope)
        self.assertTrue(can_view(scope, "004", "c", ("004",)))
        self.assertFalse(can_view(scope, "002", "c"))
        self.assertFalse(can_view(scope, "004", "other"))
        self.assertFalse(can_view(scope, "004", "c", ("002",)))
        self.assertEqual(intersect_scope(scope, frozenset()), frozenset())

    def test_sql_scope_before_count(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("create table tx(s text,c text)")
            db.executemany("insert into tx values (?,?)", [("004","a"),("004","b"),("002","a")])
            for scope, expected in [(None,3),(frozenset(),0),(normalize_scope([["004","a"]]),1)]:
                sql,args=scope_predicate(scope,"s","c")
                self.assertEqual(db.execute("select count(*) from tx where "+sql,args).fetchone()[0],expected)

    def test_invalid_and_delegation(self):
        for invalid in ["all", [["s"]], [["s",""]], [["s",1]], [["s"," c"]]]:
            with self.assertRaises(ValueError):
                normalize_scope(invalid)
        scope=normalize_scope([["004","a"]])
        eligible=normalize_scope([["004","a"],["004","b"]])
        validate_delegation(scope, scope, eligible)
        for requested in [None,eligible]:
            with self.assertRaises(ValueError):
                validate_delegation(requested,scope,eligible)
        with self.assertRaises(ValueError):
            decode_scope("null")

    def test_real_transaction_pagination(self):
        import json
        from ocpp_reports.warehouse.transaction_pagination import transaction_page
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.execute("create table current_transactions(source_id,charger_id,transaction_id,payload,imported_at)")
            db.execute("create table collector_latest(source_id,kind,record_key,payload)")
            for i, (source, charger) in enumerate([("004","a"),("004","b"),("002","a")], 1):
                p = json.dumps(dict(id=i,charger_id=charger,energy_wh=100,rfid="card"))
                db.execute("insert into current_transactions values (?,?,?,?,?)",(source,charger,i,p,"2026-01-01"))
                p = json.dumps(dict(id=i+10,charger_id=charger,energy_wh=200,rfid="card"))
                db.execute("insert into collector_latest values (?,?,?,?)",(source,"transaction",str(i+10),p))
            options = dict(source_id=None,charger_id=None,allowed_source_ids=("004","002"),
                           term="",status="",location="",date_from="",date_to="",zone="UTC",
                           view="all",page=1,card_summary=True,card_history=True)
            tables={"current_transactions","collector_latest"}
            result = transaction_page(db,tables,allowed_chargers=normalize_scope([["004","a"]]),**options)
            self.assertEqual(result["counts"],dict(all=2,success=2,failed=0,active=0))
            self.assertEqual({r["id"] for r in result["transactions"]},{1,11})
            self.assertEqual(result["cards"][0]["charges"],2)
            self.assertEqual(len(result["card_points"]),2)
            self.assertEqual(transaction_page(db,tables,allowed_chargers=frozenset(),**options)["total"],0)
