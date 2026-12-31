"""Real HTTP response parsing over in-memory worker replies."""
from http.client import HTTPException, HTTPResponse
from io import BytesIO
import unittest
from unittest.mock import Mock, patch

from ownmile.providers.http_pool import HTTPSPool, HTTPStatusError


class WorkerHTTP(unittest.TestCase):
    def request(self, status, length, body, limit=2):
        socket = Mock()
        socket.makefile.return_value = BytesIO(
            f"HTTP/1.1 {status} Status\r\nContent-Length: {length}\r\n\r\n".encode() + body)
        response = HTTPResponse(socket)
        response.begin()
        self.addCleanup(response.close)
        self.connection = Mock()
        self.connection.getresponse.return_value = response
        pool = HTTPSPool()
        self.addCleanup(pool.close)
        with patch.object(pool, "_checkout", return_value=(self.connection, False)):
            return pool.request("POST", "https://example.test/worker", max_bytes=limit)

    def test_only_complete_bounded_replies_are_accepted(self):
        for length, body in ((3, b"{} "), (3, b"{}")):
            with self.subTest(length=length, body=body):
                with self.assertRaises(HTTPException):
                    self.request(200, length, body)
                self.connection.close.assert_called_once()
                self.connection.request.assert_called_once()
        self.assertEqual(self.request(200, 2, b"{}")[2], b"{}")

    def test_only_success_statuses_acknowledge_delivery(self):
        for code in (101, 302, 307, 429, 503):
            with self.subTest(code=code):
                with self.assertRaises(HTTPStatusError) as caught:
                    self.request(code, 0, b"")
                self.assertEqual(caught.exception.code, code)
                self.connection.request.assert_called_once()
