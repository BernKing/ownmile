"""Both workers pick the same parcels without decoding unused histories."""
from unittest import TestCase
from unittest.mock import patch

from ownmile.providers import carrier, lastscanned
from ownmile.tracking import db


class CandidateHistory(TestCase):
    def test_only_unregistered_candidates_need_milestones(self):
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        shop = "sample.myshopify.com"
        lastscanned.state_schema(conn)
        with conn:
            for i in range(4):
                number = f"DEMO-{i}"
                scans = [dict(status="in_transit", time="2026-01-03T10:00:00Z")] if i % 2 else []
                db.replace_order(conn, shop, str(i), str(i), None, [dict(number=number, events=scans)])
                if i < 2:
                    lastscanned.save_state(conn, dict(number=number, source_carrier=""), f"wat_{i}", 0)
            db.replace_order(conn, "other.myshopify.com", "4", "4", None, [dict(number="demo-4")])
            db.replace_order(conn, shop, "4", "4", None, [dict(number="DEMO-4")])
        for summary, gaps, expected, reads in [(False, True, 3, 2), (True, False, 4, 2), (False, False, 4, 0)]:
            with patch.object(carrier, "has_physical_milestone", wraps=carrier.has_physical_milestone) as decode:
                rows, counts = carrier.candidate_rows(conn, 100, 10, gaps, summarize=summary, state_source="lastscanned")
                self.assertEqual(decode.call_count, reads)
            self.assertEqual([r["number"] for r in rows], [f"DEMO-{i}" for i in range(expected)])
            self.assertEqual(counts["gaps"], int(gaps or summary))
            self.assertEqual(counts["already_tracked"], 2)
            self.assertTrue(all(r["events"] is None for r in rows[:2]))
        # Dry run before the other worker has ever created its registration table.
        rows, counts = carrier.candidate_rows(conn, 100, 10, True, summarize=True)
        self.assertEqual([r["number"] for r in rows], ["DEMO-0", "DEMO-2"])
        self.assertEqual(counts["gaps"], 2)
