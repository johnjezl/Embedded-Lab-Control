"""TLS for the web server: handshakes run off the accept loop, with a limit.

Given a certificate, Werkzeug wraps its *listening* socket, and accept() on
such a socket also does the client's TLS handshake, with no timeout and in
the one thread that accepts connections. A client that connects and sends
nothing (a port scanner, a dropped laptop) therefore stops the whole server
for as long as it stays connected (D031).

Here accept() returns at once, and the handshake is done by the
connection's own request thread.
"""

from __future__ import annotations

import logging
import ssl
from typing import Any

from werkzeug.serving import WSGIRequestHandler

logger = logging.getLogger(__name__)

# Seconds a client has to complete the whole handshake.
HANDSHAKE_TIMEOUT = 10.0


class _DeferredHandshakeContext(ssl.SSLContext):
    """A server context whose sockets don't do the handshake by themselves.

    A listening SSLSocket passes its own ``do_handshake_on_connect`` on to
    the connections it accepts, so setting it here covers them too.
    """

    def wrap_socket(self, sock: Any, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        kwargs["do_handshake_on_connect"] = False
        return super().wrap_socket(sock, *args, **kwargs)


def create_ssl_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    """The web server's TLS context. Use it with ``TLSRequestHandler``."""
    context = _DeferredHandshakeContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    return context


class TLSRequestHandler(WSGIRequestHandler):
    """Does the TLS handshake in the request's thread, then serves as usual."""

    def handle(self) -> None:
        connection = self.connection
        if isinstance(connection, ssl.SSLSocket):
            previous = connection.gettimeout()
            # For do_handshake() this limits the whole handshake, not each
            # read, so a client sending a byte at a time doesn't extend it.
            connection.settimeout(HANDSHAKE_TIMEOUT)
            try:
                connection.do_handshake()
            except OSError as e:  # includes ssl.SSLError and TimeoutError
                # Not an error of ours: a scanner, plain HTTP, or a client
                # that rejects the certificate. The server closes the socket.
                logger.debug("TLS handshake with %s failed: %s", self.client_address, e)
                return
            # The limit is for the handshake only: event streams and slow
            # requests may rightly be quiet for longer.
            connection.settimeout(previous)
        super().handle()
