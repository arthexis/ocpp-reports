import sqlite3
import tempfile
from contextlib import closing
from ocpp_reports.warehouse.ingestion import ingest_page
import hashlib
from pathlib import Path
import runpy
import unittest


def page(after, ids, more=False):
    events = [{"id": n, "at": "2026-01-01T00:00:00Z", "charger_id": "fixture",
               "kind": "call", "action": "Heartbeat"} for n in ids]
    return {"schema": "ocpp-csms/export/v1", "data": {
        "source_id": "demo", "events": events, "status": {}, "energy": [],
        "transactions": [], "cursor": {"after": after, "next": ids[-1] if ids else after,
                                        "more": more}}}


SOURCE = hashlib.sha256(b"demo").hexdigest()
WITNESS = dict(source=SOURCE, head=9, count=3,
               events="75a0cc231ba33c6cab58ff8bbcb167e7ff0b0d03a3795a34cf85074458d7ac53")
verify = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                            "recovery/group-reports-replay.py"))["verify_warehouse"]


class ReportsRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "restored.db"
        ingest_page(self.db, page(0, [2], True))
        ingest_page(self.db, page(2, [6, 9]))

    def test_sparse_replay(self):
        result = verify(self.db, [WITNESS], {SOURCE: 2})
        self.assertEqual(result["replayed"], {SOURCE: 9})

    def test_ahead_or_unknown_cursor(self):
        for cursor in (3, 10, False, -1):
            self.assertRaises(ValueError, verify, self.db, [WITNESS], {SOURCE: cursor})

    def test_duplicate_or_changed_namespace(self):
        self.assertRaises(ValueError, verify, self.db, [WITNESS] * 2, {SOURCE: 2})
        other = "a" * 64
        self.assertRaises(ValueError, verify, self.db, [dict(WITNESS, source=other)], {other: 2})

    def test_missing_interior_event_at_same_head(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DELETE FROM events WHERE event_id=6")
            db.commit()
        self.assertRaises(ValueError, verify, self.db, [WITNESS], {SOURCE: 2})

    def test_changed_payload(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE events SET payload=replace(payload,'Heartbeat','BootNotification')")
            db.commit()
        self.assertRaises(ValueError, verify, self.db, [WITNESS], {SOURCE: 2})
