"""Overlapping store jobs share a per-database carrier allowance."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ownmile.providers import http_pool, lastscanned
from ownmile.tracking import db


class WorkerBudget(unittest.TestCase):
    def test_concurrent_shop_jobs_cannot_both_spend_the_last_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.db"
            with closing(db.connect(path)) as conn, conn:
                for i in (1, 2):
                    db.replace_order(conn, f"sample-{i}.myshopify.com", str(i), str(i), None,
                                     [dict(number=f"DEMO-{i}")])
            argv = ["lastscanned", "--db", str(path), "--max-create", "1", "--max-create-31-days", "1"]
            created = []
            checking = False

            def worker(i):
                with patch("sys.argv", argv + ["--shop", f"sample-{i}.myshopify.com"]):
                    self.assertEqual(lastscanned.main(), 0)

            def reply(url, body=None):
                nonlocal checking
                if url == "/account":
                    if not checking:
                        checking = True
                        worker(2)
                    return {"dailyLimit": None}
                self.assertEqual(url, "/watches")
                created.append(body["trackingNumber"])
                return {"id": "wat_example", **body}

            def immediate(path, **options):
                return http_pool.bounded_flock(path, wait_seconds=0)

            with patch.object(lastscanned, "bounded_flock", immediate), patch("builtins.print"), \
                    patch.dict(os.environ, {"LASTSCANNED_API_KEY": "example"}, clear=True), \
                    patch.object(lastscanned.Lastscanned, "request", side_effect=reply):
                worker(1)
                worker(2)
            self.assertEqual(len(created), 1)
