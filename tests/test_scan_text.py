"""Public milestones are derived from structured state or local wording only."""
import unittest
from unittest.mock import patch

from ownmile.tracking import filters


class ScanText(unittest.TestCase):
    def test_phrase_checks_do_not_rescan_a_whole_history(self):
        description = "Previous scan. " * 60 + "Not successfully delivered. In transit."
        with patch.object(filters, "_UNCONFIRMED", wraps=filters._UNCONFIRMED) as negative:
            self.assertEqual(filters._scan_state_str.__wrapped__(description), "in_transit")
        self.assertGreaterEqual(negative.search.call_count, 2)
        for call in negative.search.call_args_list:
            text, *span = call.args
            start, end = span or (0, len(text))
            self.assertLessEqual(end - start, 256)
        self.assertIsNone(filters._scan_state("Successfully delivered if confirmed"))
        self.assertIsNone(filters._scan_state("No se ha entregado al destinatario"))

    def test_origin_labels_are_still_omitted_from_the_public_history(self):
        for text in ("Guangzhou, China", "深圳市, P.R.C.", "China mainland / Hong Kong"):
            with self.subTest(text=text):
                self.assertEqual(filters.public_milestones([dict(time="2026-03-01", text=text)]), [])
        result = filters.public_milestones([dict(time="2026-03-01", text="Guangzhou, China. In transit.")])
        self.assertEqual(result, [{"time": "2026-03-01", "status": "in_transit"}])
