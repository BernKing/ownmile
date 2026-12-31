"""A client that stops halfway must not hold a server thread."""
import errno
import logging
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ownmile.operations import web_server


class WebServerTests(unittest.TestCase):
    def test_stalled_request_is_dropped_without_a_traceback(self):
        with socket.create_server(("127.0.0.1", 0)) as listener, patch.object(web_server, "READ_TIMEOUT", 1):
            log = logging.Logger("test")
            web_server.post_worker_init(SimpleNamespace(
                sockets=[SimpleNamespace(sock=listener)], log=SimpleNamespace(error_log=log)))
            with socket.create_connection(listener.getsockname()):
                accepted, _ = listener.accept()
                with accepted, self.assertRaises(BlockingIOError) as caught:
                    accepted.setblocking(True)
                    accepted.recv(1)
        self.assertEqual(caught.exception.errno, errno.EAGAIN)
        for error, shown in ((caught.exception, False), (OSError(errno.EIO, "disk"), True)):
            record = log.makeRecord("test", logging.ERROR, "", 0, "", (), (type(error), error, None))
            self.assertEqual(bool(log.filter(record)), shown)


if __name__ == "__main__":
    unittest.main()
