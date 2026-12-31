"""Remote diagnostic text must stay out of operator job logs."""
from contextlib import redirect_stderr
from http.client import BadStatusLine
from io import StringIO
import sys
import unittest
from unittest.mock import patch

from ownmile.operations import alerts


class AlertErrors(unittest.TestCase):
    def test_bad_reply_reports_only_the_error_type(self):
        message = "example response text"
        args = ["alerts", "--db", ":memory:", "--shop", "example.test", "--send",
                "--webhook-url", "https://alerts.example.test/event"]
        errors = StringIO()
        with patch.object(sys, "argv", args), redirect_stderr(errors), \
                patch.object(alerts, "detect_anomalies", return_value=[{"alert_type": "pickup_pending",
                              "orders": [], "number": "sample", "detail": "sample"}]), \
                patch.object(alerts, "_safe_webhook_url", return_value=args[-1]), \
                patch.object(alerts._POOL, "request", side_effect=BadStatusLine(message)), \
                patch.object(alerts.time, "sleep"):
            self.assertEqual(alerts.main(), 1)
        self.assertIn("BadStatusLine", errors.getvalue())
        self.assertFalse(message in errors.getvalue())
