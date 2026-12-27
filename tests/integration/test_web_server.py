"""The web server keeps serving while clients stall, and drops them."""

import http.client
import shutil
import socket
import ssl
import subprocess
import threading
import time

import pytest
from click.testing import CliRunner
from flask import Flask, request
from werkzeug.serving import make_server

from labctl.cli import main
from labctl.web import server as web_server


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    d = tmp_path_factory.mktemp("tls")
    cert_file, key_file = d / "cert.pem", d / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
        ],
        check=True,
        capture_output=True,
    )
    return str(cert_file), str(key_file)


@pytest.fixture
def web_port(cert, tmp_path, monkeypatch):
    """`labctl web` with a certificate, on a free port, in a thread."""
    args = ["--cert", cert[0], "--key", cert[1]]
    yield from serve(args, "https", tmp_path, monkeypatch)


@pytest.fixture
def plain_port(tmp_path, monkeypatch):
    """The same without a certificate."""
    yield from serve([], "http", tmp_path, monkeypatch)


def serve(args, scheme, tmp_path, monkeypatch):
    started = {}

    def run(self, host, port, debug, **options):
        started.update(options)

    monkeypatch.setattr(Flask, "run", run)
    config = tmp_path / "config.yaml"
    config.write_text(f"database_path: {tmp_path / 'labctl.db'}\n")
    result = CliRunner().invoke(
        main,
        ["-c", str(config), "web", *args],
    )
    assert result.exit_code == 0, result.output
    assert f"{scheme}://" in result.output

    # Serve with exactly the options the command passes on.
    app = Flask("tls-test")

    @app.route("/")
    def index():
        return "ok"

    @app.route("/echo", methods=["POST"])
    def echo():
        return request.get_data()

    @app.route("/slow")
    def slow():
        def body():
            yield "first "
            time.sleep(1.0)
            yield "second"

        return body()

    server = make_server("127.0.0.1", 0, app, threaded=True, **started)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield server.port
    server.shutdown()
    thread.join(5)


def get(port, path="/"):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=context)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


def closed_by_server(sock, within):
    sock.settimeout(within)
    try:
        while sock.recv(4096):  # a TLS alert may come first
            pass
    except ConnectionError:
        pass
    except TimeoutError:
        return False
    return True


def test_silent_clients_do_not_block_others(web_port):
    silent = [socket.create_connection(("127.0.0.1", web_port)) for _ in range(5)]
    try:
        assert get(web_port) == (200, "ok")
        # A record header without its record: the handshake has begun.
        silent[0].sendall(b"\x16\x03\x01\x02\x00")
        assert get(web_port) == (200, "ok")
    finally:
        for sock in silent:
            sock.close()


def test_stalled_handshake_is_dropped(web_port, monkeypatch):
    monkeypatch.setattr(web_server, "HANDSHAKE_TIMEOUT", 0.3)
    with socket.create_connection(("127.0.0.1", web_port)) as sock:
        assert closed_by_server(sock, within=5)


def test_trickling_client_does_not_extend_the_limit(web_port, monkeypatch):
    monkeypatch.setattr(web_server, "HANDSHAKE_TIMEOUT", 0.5)
    with socket.create_connection(("127.0.0.1", web_port)) as sock:
        sock.sendall(b"\x16\x03\x01\x02\x00")
        start = time.monotonic()
        with pytest.raises(OSError):
            while time.monotonic() - start < 5:
                sock.sendall(b"\x00")
                time.sleep(0.1)
        assert time.monotonic() - start < 4


def test_failed_handshake_is_quiet_and_harmless(web_port, capfd):
    with socket.create_connection(("127.0.0.1", web_port)) as sock:
        sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert closed_by_server(sock, within=5)
    assert get(web_port) == (200, "ok")
    assert "Traceback" not in capfd.readouterr().err


def test_limit_ends_with_the_handshake(web_port, monkeypatch):
    """A response, or a client, may be quiet for longer than the limit."""
    monkeypatch.setattr(web_server, "HANDSHAKE_TIMEOUT", 0.5)
    assert get(web_port, "/slow") == (200, "first second")

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", web_port), timeout=5) as raw:
        with context.wrap_socket(raw) as sock:
            time.sleep(1.0)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            assert sock.recv(4096).startswith(b"HTTP/1.1 200")


def tls_client(port):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(("127.0.0.1", port), timeout=5)
    return context.wrap_socket(raw)


@pytest.mark.parametrize("sent", [b"", b"GET / HTTP/1.1\r\nHost: x\r\n"])
def test_client_silent_after_the_handshake_is_dropped(
    web_port, monkeypatch, capfd, sent
):
    monkeypatch.setattr(web_server, "REQUEST_TIMEOUT", 0.3)
    with tls_client(web_port) as sock:
        sock.sendall(sent)
        assert closed_by_server(sock, within=5)
    assert get(web_port) == (200, "ok")
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.parametrize("sent", [b"", b"GET / HTTP/1.1\r\nHost: x\r\n"])
def test_silent_plain_http_client_is_dropped(plain_port, monkeypatch, sent):
    monkeypatch.setattr(web_server, "REQUEST_TIMEOUT", 0.3)
    with socket.create_connection(("127.0.0.1", plain_port)) as sock:
        sock.sendall(sent)
        assert closed_by_server(sock, within=5)


def test_request_limit_ends_with_the_headers(web_port, monkeypatch):
    """A slow response and a pause before the body outlast the limit."""
    monkeypatch.setattr(web_server, "REQUEST_TIMEOUT", 0.4)
    assert get(web_port, "/slow") == (200, "first second")
    with tls_client(web_port) as sock:
        sock.sendall(b"POST /echo HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\n")
        time.sleep(1.0)
        sock.sendall(b"body")
        reply = b""
        while chunk := sock.recv(4096):
            reply += chunk
    assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"body")
