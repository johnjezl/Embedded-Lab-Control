"""
CLI tests for inventory listing, export/import, `log` and `user` (#48).
"""

import json
import re
import signal
import socket
import threading

import pytest
import yaml
from click.testing import CliRunner

from labctl.cli import main
from labctl.core.manager import get_manager
from labctl.core.models import AddressType, PlugType, PortType, Status


class Lab:
    """A scratch config and database, and the CLI run against them."""

    def __init__(self, path, extra=""):
        path.mkdir(exist_ok=True)
        self.dev_dir = path / "dev"
        self.dev_dir.mkdir()
        self.config = path / "config.yaml"
        self.config.write_text(
            f"database_path: {path / 'labctl.db'}\n"
            f"serial:\n  dev_dir: {self.dev_dir}\n{extra}"
        )
        self.manager = get_manager(path / "labctl.db")

    def run(self, *args):
        return CliRunner().invoke(main, ["-c", str(self.config), *map(str, args)])

    def ok(self, *args):
        result = self.run(*args)
        assert result.exit_code == 0, result.output
        return result.output


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path / "lab")


@pytest.fixture
def full_lab(lab):
    """One board with everything `export` writes, and a bare one."""
    m = lab.manager
    adapter = m.create_serial_device(
        name="ftdi-1", usb_path="1-2.3", vendor="0403", model="6001", serial_number="A1"
    )
    board = m.create_sbc(
        name="pi-a", project="alpha", description="first", ssh_user="lab"
    )
    m.update_sbc(board.id, status=Status.ONLINE, custody_ack_required=True)
    m.assign_serial_port(
        sbc_id=board.id,
        port_type=PortType.CONSOLE,
        device_path="/dev/lab/pi-a",
        tcp_port=4100,
        baud_rate=9600,
        alias="a-console",
        serial_device_id=adapter.id,
    )
    m.set_network_address(
        sbc_id=board.id,
        address_type=AddressType.ETHERNET,
        ip_address="192.0.2.10",
        mac_address="02:00:00:00:00:01",
        hostname="pi-a.example",
    )
    m.assign_power_plug(
        sbc_id=board.id,
        plug_type=PlugType.TASMOTA,
        address="192.0.2.20",
        plug_index=2,
    )
    sdwire = m.create_sdwire_device(
        name="sdw-1", serial_number="sd-serial", device_type="sdwirec"
    )
    m.assign_sdwire(board.id, sdwire.id)
    m.create_sbc(name="pi-b", project="beta")
    return lab


class TestList:
    def test_no_boards(self, lab):
        assert "No SBCs configured" in lab.ok("list")

    def test_table(self, full_lab):
        rows = {
            line.split()[0]: line.split()
            for line in full_lab.ok("list").split("\n")
            if line
        }
        assert rows["pi-a"] == ["pi-a", "alpha", "online", "tcp:4100", "192.0.2.10"]
        assert rows["pi-b"][3:] == ["-", "-"]

    def test_filters(self, full_lab):
        by_project = full_lab.ok("list", "--project", "beta")
        assert "pi-b" in by_project and "pi-a" not in by_project
        by_status = full_lab.ok("list", "--status", "online")
        assert "pi-a" in by_status and "pi-b" not in by_status


class TestPortList:
    def test_no_ports(self, lab):
        output = lab.ok("port", "list", "--unassigned")
        assert "No serial ports assigned" in output
        assert "No unassigned devices in" in output

    def test_table(self, full_lab):
        row = full_lab.ok("port", "list").splitlines()[-1].split()
        assert row == ["pi-a", "console", "a-console", "/dev/lab/pi-a", "4100", "9600"]

    def test_unassigned_devices(self, lab):
        board = lab.manager.create_sbc(name="pi-a")
        lab.manager.assign_serial_port(
            sbc_id=board.id,
            port_type=PortType.CONSOLE,
            device_path=str(lab.dev_dir / "used"),
        )
        (lab.dev_dir / "used").symlink_to("/dev/null")
        (lab.dev_dir / "absolute").symlink_to("/dev/null")
        (lab.dev_dir / "relative").symlink_to("target")
        (lab.dev_dir / "plain-file").touch()

        output = lab.ok("port", "list", "--unassigned")
        listed = output.split("Unassigned devices in")[1].splitlines()[3:]
        assert [line.split() for line in listed if line] == [
            ["absolute", "/dev/null"],
            ["relative", str((lab.dev_dir / "target").resolve())],
        ]


class TestExportImport:
    def test_nothing_to_export(self, lab, tmp_path):
        out = tmp_path / "out.yaml"
        assert "No SBCs to export" in lab.ok("export", "-o", out)
        assert not out.exists()

    @pytest.mark.parametrize(
        "fmt, load", [("yaml", yaml.safe_load), ("json", json.loads)]
    )
    def test_stdout(self, full_lab, fmt, load):
        data = load(full_lab.ok("export", "--format", fmt))
        assert data["serial_devices"] == [
            {
                "name": "ftdi-1",
                "usb_path": "1-2.3",
                "vendor": "0403",
                "model": "6001",
                "serial_number": "A1",
            }
        ]
        boards = {b["name"]: b for b in data["sbcs"]}
        assert boards["pi-a"]["power_plug"] == {
            "type": "tasmota",
            "address": "192.0.2.20",
            "index": 2,
        }
        assert boards["pi-a"]["custody_ack_required"] is True
        assert not {"serial_ports", "power_plug", "sdwire"} & set(boards["pi-b"])

    @pytest.mark.parametrize("filename", ["out.yaml", "out.json", "out.txt"])
    def test_round_trip(self, full_lab, tmp_path, filename):
        """An export imported into an empty lab exports the same again."""
        out = tmp_path / filename
        fmt = "json" if filename.endswith(".json") else "yaml"
        assert "Exported 2 SBC(s)" in full_lab.ok("export", "-f", fmt, "-o", out)

        other = Lab(tmp_path / "other")
        output = other.ok("import", out)
        assert "Created serial device: ftdi-1" in output
        assert "2 created, 0 updated, 0 skipped" in output

        before = json.loads(full_lab.ok("export", "-f", "json"))
        after = json.loads(other.ok("export", "-f", "json"))
        for board in before["sbcs"] + after["sbcs"]:
            del board["status"]  # not imported
        assert after == before

    def test_existing_boards_skipped_or_updated(self, full_lab, tmp_path):
        path = tmp_path / "in.yaml"
        path.write_text(
            "serial_devices: [{name: ftdi-1, usb_path: '9-9'}]\n"
            "sbcs: [{name: pi-b, project: gamma}]\n"
        )
        output = full_lab.ok("import", path)
        assert "Skipping existing SBC: pi-b" in output
        assert "0 created, 0 updated, 1 skipped" in output
        assert full_lab.manager.get_sbc_by_name("pi-b").project == "beta"

        output = full_lab.ok("import", "--update", path)
        assert "Serial device already exists: ftdi-1" in output
        assert "0 created, 1 updated, 0 skipped" in output
        assert full_lab.manager.get_sbc_by_name("pi-b").project == "gamma"
        assert full_lab.manager.get_serial_device_by_name("ftdi-1").usb_path == "1-2.3"

    def test_problem_entries_are_reported(self, full_lab, tmp_path):
        path = tmp_path / "in.yaml"
        path.write_text(
            "serial_devices: [{usb_path: '9-9'}]\n"
            "sbcs:\n"
            "- {project: nameless}\n"
            "- name: pi-c\n"
            "  custody_ack_required: maybe\n"
            "  serial_ports: [{type: console, device: /dev/lab/c, tcp_port: 4100}]\n"
        )
        output = full_lab.ok("import", path)
        assert "Skipping SBC without name" in output
        assert "custody_ack_required must be true or false, not 'maybe'" in output
        assert "pi-c: console port not assigned" in output
        assert "1 created, 0 updated, 1 skipped" in output
        assert full_lab.manager.get_sbc_by_name("pi-c").custody_ack_required is False

    def test_no_boards_in_file(self, lab, tmp_path):
        path = tmp_path / "in.json"
        path.write_text("{}")
        assert "No SBCs found in import file" in lab.ok("import", path)


class ConsoleServer:
    """A TCP server that sends one canned chunk per connection, then closes.

    After the last chunk it stops listening, so a further connection is
    refused rather than left waiting for data.
    """

    def __init__(self, *chunks):
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(5)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, args=(chunks,), daemon=True)
        self._thread.start()

    def _serve(self, chunks):
        with self._listener:
            for chunk in chunks:
                try:
                    conn, _ = self._listener.accept()
                except TimeoutError:  # the test made fewer connections
                    return
                with conn:
                    conn.sendall(chunk)

    def close(self):
        self._thread.join(10)
        assert not self._thread.is_alive()


@pytest.fixture
def console(lab):
    """Start a console server and give board pi-a a console port on it."""
    servers = []

    def start(*chunks):
        server = ConsoleServer(*chunks)
        servers.append(server)
        board = lab.manager.create_sbc(name="pi-a")
        lab.manager.assign_serial_port(
            sbc_id=board.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/pi-a",
            tcp_port=server.port,
        )

    yield start
    for server in servers:
        server.close()


class TestLog:
    @pytest.fixture(autouse=True)
    def _deadline(self):
        """`log` loops until stopped; interrupt it wherever it is stuck."""

        def expired(_signum, _frame):
            raise AssertionError("log didn't finish in 30 s")

        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, 30)
        yield
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    @pytest.fixture(autouse=True)
    def _no_endless_reconnect(self, monkeypatch):
        """`log` reconnects forever; fail at the first unexpected retry."""

        def unexpected(_seconds):
            raise AssertionError("log tried to reconnect")

        monkeypatch.setattr("time.sleep", unexpected)

    def test_lines_to_file(self, lab, console, tmp_path):
        console(b"one\r\ntwo \xff\nthree\n")
        out = tmp_path / "out.log"
        output = lab.ok("log", "pi-a", "-n", "2", "--no-timestamp", "-o", out)
        assert "Will capture 2 lines then exit" in output
        assert "Captured 2 lines" in output
        assert "one" not in output.splitlines()  # echoed only with --follow
        assert out.read_text() == "one\ntwo \ufffd\n"

    def test_default_file_and_timestamps(self, lab, console, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        console(b"one\n")
        lab.ok("log", "pi-a", "-n", "1")
        (out,) = tmp_path.glob("pi-a-*.log")
        assert re.fullmatch(
            r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\] one\n", out.read_text()
        )

    def test_reconnects_after_a_drop(self, lab, console, tmp_path, monkeypatch):
        sleeps = []

        def one_retry(seconds):
            sleeps.append(seconds)
            assert len(sleeps) == 1, "log reconnected more than once"

        monkeypatch.setattr("time.sleep", one_retry)
        console(b"one\n", b"two\n")
        out = tmp_path / "out.log"
        output = lab.ok("log", "pi-a", "-f", "-n", "2", "--no-timestamp", "-o", out)
        assert out.read_text() == "one\ntwo\n"
        echoed = [line for line in output.splitlines() if line in ("one", "two")]
        assert echoed == ["one", "two"]
        assert output.count("Connected to localhost") == 2
        assert "Disconnected. Reconnecting in 2s" in output
        assert sleeps == [2]

    def test_ctrl_c_reports_the_count(self, lab, console, tmp_path, monkeypatch):
        def interrupt(_seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr("time.sleep", interrupt)
        console(b"one\n")
        output = lab.ok("log", "pi-a", "-o", tmp_path / "out.log")
        assert "Press Ctrl+C to stop" in output
        assert "Logged 1 lines to" in output

    def test_refusals(self, lab):
        board = lab.manager.create_sbc(name="pi-a")
        result = lab.run("log", "nope")
        assert result.exit_code == 1 and "'nope' not found" in result.output
        result = lab.run("log", "pi-a")
        assert result.exit_code == 1 and "No console port assigned" in result.output
        lab.manager.assign_serial_port(
            sbc_id=board.id, port_type=PortType.CONSOLE, device_path="/dev/lab/pi-a"
        )
        # Assigning always picks a TCP port; only an old row can lack one.
        lab.manager.db.execute_modify("UPDATE serial_ports SET tcp_port = NULL")
        result = lab.run("log", "pi-a")
        assert result.exit_code == 1 and "no TCP port configured" in result.output


@pytest.fixture
def type_passwords(monkeypatch):
    """Answer getpass prompts with the given passwords, in order."""

    def answer(*passwords):
        replies = iter(passwords)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(replies))

    return answer


class TestUser:
    def test_added_user_verifies(self, lab, tmp_path, type_passwords):
        """`user add`'s snippet works as config, as `user verify` shows."""
        type_passwords("s3cret", "s3cret")
        snippet = lab.ok("user", "add", "ann")
        authed = Lab(
            tmp_path / "authed", "auth:\n  enabled: true\n  users:\n" + snippet
        )

        type_passwords("s3cret")
        assert "Password is correct" in authed.ok("user", "verify", "ann")
        type_passwords("wrong")
        result = authed.run("user", "verify", "ann")
        assert result.exit_code == 1 and "Password is incorrect" in result.output

    def test_verify_unknown_user(self, lab):
        result = lab.run("user", "verify", "bob")
        assert result.exit_code == 1
        assert "auth is not enabled" in result.output
        assert "user 'bob' not found" in result.output

    def test_hash_password(self, lab, type_passwords):
        from werkzeug.security import check_password_hash

        type_passwords("s3cret", "s3cret")
        assert check_password_hash(lab.ok("user", "hash-password").strip(), "s3cret")

    @pytest.mark.parametrize("command", [["hash-password"], ["add", "ann"]])
    def test_bad_password_input(self, lab, type_passwords, command):
        type_passwords("")
        result = lab.run("user", *command)
        assert result.exit_code == 1 and "empty password" in result.output
        type_passwords("one", "two")
        result = lab.run("user", *command)
        assert result.exit_code == 1 and "do not match" in result.output
