"""Gunicorn settings for the managed server. Stalled clients must not hold every thread."""
import socket
import struct

READ_TIMEOUT = 5
threads = 64


def post_worker_init(worker):
    # Accepted sockets inherit this. Gunicorn has no read timeout for a half-sent request.
    limit = struct.pack("ll", READ_TIMEOUT, 0)
    for listener in worker.sockets:
        listener.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, limit)
    # Anyone can cause these. A traceback for each would fill the log.
    worker.log.error_log.addFilter(lambda record: not (
        record.exc_info and isinstance(record.exc_info[1], BlockingIOError)))
