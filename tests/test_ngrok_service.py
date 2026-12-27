"""Tests for the ngrok s6 service (add-on 5.9.3): the tunnel forwards the
dedicated loopback listener with PROXY protocol, never the LAN listener, and
runs only while that listener refuses clients without valid MQTT credentials.

The service script runs with plain bash under bashio's shell options, a stub
bashio reading a temporary options.json, the listener library at its
repository path, `ngrok` replaced by a stub that prints its arguments and stays
up, and a small fake broker in place of EMQX's listener: it reads the PROXY
protocol header and the MQTT CONNECT the check sends and answers with the
CONNACK code its policy gives.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "emqx/rootfs/etc/s6-overlay/s6-rc.d/ngrok/run"
LIB = ROOT / "emqx/rootfs/usr/lib/woow-emqx/ngrok-listener.sh"

BASHIO_STUB = r"""
bashio::log.info() { echo "[INFO] $*"; }
bashio::log.warning() { echo "[WARNING] $*"; }
bashio::log.error() { echo "[ERROR] $*"; }
bashio::config() {
    case "$1" in
        'env_vars|keys') jq -r '.env_vars | keys[]' "${TEST_OPTIONS}" ;;
        env_vars\[*\].name) jq -r ".env_vars[${1//[^0-9]/}].name" "${TEST_OPTIONS}" ;;
        env_vars\[*\].value) jq -r ".env_vars[${1//[^0-9]/}].value" "${TEST_OPTIONS}" ;;
        *) jq -r --arg k "$1" '.[$k] // empty' "${TEST_OPTIONS}" ;;
    esac
}
bashio::config.true() { [[ "$(bashio::config "$1")" == "true" ]]; }
bashio::config.has_value() { [[ -n "$(bashio::config "$1")" ]]; }
"""



def SECURE(username):  # EMQX with an authenticator: no username -> 5, unknown user -> 4
    return 5 if username is None else 4


def OPEN(username):  # no authenticator at all
    return 0


def USERNAME_ONLY(username):  # quick_deny_anonymous with an empty authentication chain
    return 5 if username is None else 0


def SILENT(username):  # no MQTT answer
    return None


class FakeBroker:
    """Accepts connections like EMQX's ngrok listener and records what came in."""

    def __init__(self, policy):
        self.policy = policy
        self.seen: list[dict] = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    self.handle(conn)
                except (OSError, ValueError, IndexError):
                    pass

    def handle(self, conn) -> None:
        stream = conn.makefile("rb")
        proxy = stream.readline()
        fixed = stream.read(2)
        body = stream.read(fixed[1])
        assert fixed[0] == 0x10 and body[:7] == b"\x00\x04MQTT\x04"
        flags, pos = body[7], 10
        fields = []
        while pos < len(body):
            size = int.from_bytes(body[pos:pos + 2], "big")
            fields.append(body[pos + 2:pos + 2 + size].decode())
            pos += 2 + size
        username = fields[1] if flags & 0x80 else None
        password = fields[2] if flags & 0x40 else None
        self.seen.append({"proxy": proxy, "client_id": fields[0], "username": username,
                          "password": password, "keepalive": int.from_bytes(body[8:10], "big")})
        code = self.policy(username)
        if code is None:
            return
        if isinstance(code, bytes):  # a raw (broken) answer, then the connection closes
            conn.sendall(code)
            return
        if isinstance(code, tuple):  # ("late", seconds, code): the CONNACK comes too late
            time.sleep(code[1])
            code = code[2]
        conn.sendall(bytes([0x20, 0x02, 0x00, code]))
        if code == 0:
            self.seen[-1]["after"] = stream.read(2)

    def close(self) -> None:
        self.sock.close()


class NgrokHarness(unittest.TestCase):
    def setUp(self) -> None:
        for tool in ("jq", "timeout", "od"):
            if shutil.which(tool) is None:
                self.skipTest(f"{tool} is required")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        real_sleep = shutil.which("sleep")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stubs = {
            "ngrok": f'echo "NGROK $*"\necho "NGROK_ENV token=${{NGROK_AUTHTOKEN:-}}"\nexec {real_sleep} 30',
            "sleep": 'echo "SLEEP $*"',
            "curl": "exit 7",
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text(f"#!/bin/bash\n{body}\n")
            stub.chmod(0o755)
        self.path = f"{bin_dir}:{os.environ['PATH']}"

    def broker(self, policy) -> FakeBroker:
        broker = FakeBroker(policy)
        self.addCleanup(broker.close)
        return broker

    def free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def run_service(self, port: int, rounds: int = 1, env_vars=(), default_intervals=False, **options):
        opts = {"ngrok_enabled": True, "ngrok_authtoken": "tok-123", "ngrok_proxy_protocol": True,
                **options, "env_vars": [{"name": n, "value": v} for n, v in env_vars]}
        (self.tmp / "options.json").write_text(json.dumps(opts))
        script = RUN.read_text(encoding="utf-8")
        # bashio runs every script with these options.
        script = script.replace("#!/command/with-contenv bashio",
                                "#!/bin/bash\nset -o errexit -o errtrace -o nounset -o pipefail")
        script = script.replace("source /usr/lib/woow-emqx/ngrok-listener.sh",
                                BASHIO_STUB + f"\nsource {LIB}")
        path = self.tmp / "run"
        path.write_text(script)
        env = {"PATH": self.path, "TEST_OPTIONS": str(self.tmp / "options.json"),
               "WOOW_EMQX_NGROK_PORT": str(port), "WOOW_EMQX_NGROK_ROUNDS": str(rounds),
               "WOOW_EMQX_NGROK_WAIT_SECONDS": "0", "WOOW_EMQX_NGROK_RECHECK_SECONDS": "0",
               "WOOW_EMQX_NGROK_ANNOUNCE_TRIES": "1", "WOOW_EMQX_PROBE_TIMEOUT": "2"}
        if default_intervals:  # `sleep` is a stub that only prints its argument
            del env["WOOW_EMQX_NGROK_WAIT_SECONDS"], env["WOOW_EMQX_NGROK_RECHECK_SECONDS"]
        return subprocess.run(["bash", str(path)], env=env, capture_output=True, text=True, timeout=60)

    @staticmethod
    def ngrok_lines(proc) -> list[str]:
        """Arguments of each ngrok start, from the service's own log line (the
        stub's output may be cut short when the last test round stops it)."""
        prefix = "[INFO] Starting ngrok "
        return [l[len(prefix):].split("（", 1)[0] for l in proc.stdout.splitlines()
                if l.startswith(prefix)]


class IdleTest(NgrokHarness):
    def test_disabled_ngrok_stays_idle(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_enabled=False)
        self.assertIn("SLEEP infinity", proc.stdout)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertEqual(broker.seen, [])

    def test_missing_authtoken_stays_idle(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_authtoken="")
        self.assertIn("SLEEP infinity", proc.stdout)
        self.assertIn("[ERROR]", proc.stdout)
        self.assertEqual(self.ngrok_lines(proc), [])

    def test_proxy_protocol_off_never_opens_the_tunnel(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_proxy_protocol=False)
        self.assertIn("SLEEP infinity", proc.stdout)
        self.assertIn("[ERROR]", proc.stdout)
        self.assertIn("127.0.0.1", proc.stdout)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertEqual(broker.seen, [], "nothing is even checked")


class AuthenticatedTunnelTest(NgrokHarness):
    def test_secure_listener_starts_the_tunnel_on_the_dedicated_listener(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port)
        self.assertEqual(self.ngrok_lines(proc),
                         [f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 --log stdout"],
                         proc.stdout + proc.stderr)

    def test_check_sends_proxy_header_and_both_logins(self) -> None:
        broker = self.broker(SECURE)
        self.run_service(broker.port)
        self.assertEqual(len(broker.seen), 2)
        anonymous, made_up = broker.seen
        for attempt in broker.seen:
            self.assertTrue(attempt["proxy"].startswith(b"PROXY TCP4 127.0.0.1 127.0.0.1 "))
            self.assertTrue(attempt["proxy"].endswith(f" {broker.port}\r\n".encode()))
            self.assertTrue(attempt["client_id"].startswith("woow-check-"))
            self.assertEqual(attempt["keepalive"], 60)
        self.assertIsNone(anonymous["username"])
        self.assertIsNone(anonymous["password"])
        self.assertTrue(made_up["username"].startswith("woow-check-"))
        self.assertTrue(made_up["password"])
        self.assertNotEqual(anonymous["client_id"], made_up["client_id"])

    def test_reserved_address_is_passed_on(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_tcp_addr="203.0.113.7:20000")
        self.assertEqual(self.ngrok_lines(proc), [
            f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 "
            "--remote-addr=203.0.113.7:20000 --log stdout"])

    def test_token_only_in_the_environment(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, rounds=2)
        self.assertEqual(len(self.ngrok_lines(proc)), 1)
        self.assertNotIn("tok-123", proc.stdout.replace("NGROK_ENV token=tok-123", ""))
        script = RUN.read_text(encoding="utf-8")
        self.assertIn("export NGROK_AUTHTOKEN", script)
        self.assertNotIn("--authtoken", script)

    def test_moved_lan_listener_does_not_change_the_target(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, env_vars=[("EMQX_LISTENERS__TCP__DEFAULT__BIND", "1885")])
        self.assertEqual(self.ngrok_lines(proc),
                         [f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 --log stdout"])

    def test_service_never_mentions_the_lan_port(self) -> None:
        self.assertNotIn("1883", RUN.read_text(encoding="utf-8").replace("11883", ""))


class ReservedAddressFormatTest(NgrokHarness):
    """ngrok_tcp_addr follows the PaaS rule for ngrok.remoteAddr (format host_port, 5.9.6)."""

    VALID = {
        "1.tcp.ngrok.io:12345": "1.tcp.ngrok.io:12345",
        "203.0.113.7:20000": "203.0.113.7:20000",
        "  1.TCP.NGROK.IO:12345  ": "1.tcp.ngrok.io:12345",
        "tcp://1.tcp.ngrok.io:12345/": "1.tcp.ngrok.io:12345",
        "a-b.example.com:1": "a-b.example.com:1",
        "x.example.com:65535": "x.example.com:65535",
    }
    INVALID = ["localhost:1883", "1.tcp.ngrok.io", "1.tcp.ngrok.io:0", "1.tcp.ngrok.io:65536",
               "1.tcp.ngrok.io:123456", "-a.example.com:1", "a-.example.com:1", "a..b:1",
               "1.tcp.ngrok.io:12345/path", "x;touch /tmp/x", "tcp://bad host;touch /tmp/x",
               "http://1.tcp.ngrok.io:12345", "\u00e4.example.com:1", "1.tcp.ngrok.io:12345:1",
               ("a" * 64) + ".example.com:1", ".".join(["a" * 63] * 4) + ".io:1"]

    def addr(self, value: str):
        script = f"source {LIB}\nwoow_emqx::ngrok_remote_addr \"$1\""
        return subprocess.run(["bash", "-c", script, "addr", value], capture_output=True, text=True,
                              timeout=10, env={"PATH": os.environ["PATH"], "LANG": "C.UTF-8"})

    def test_only_blanks_is_not_set(self) -> None:
        proc = self.addr("   ")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""), proc.stderr)
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_tcp_addr="   ")
        self.assertEqual(self.ngrok_lines(proc),
                         [f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 --log stdout"])
        self.assertNotIn("[ERROR]", proc.stdout)

    def test_valid_addresses_are_normalised(self) -> None:
        for raw, want in self.VALID.items():
            with self.subTest(raw=raw):
                proc = self.addr(raw)
                self.assertEqual((proc.returncode, proc.stdout), (0, want), proc.stderr)

    def test_invalid_addresses_are_refused(self) -> None:
        for raw in self.INVALID:
            with self.subTest(raw=raw):
                proc = self.addr(raw)
                self.assertEqual((proc.returncode, proc.stdout), (1, ""), proc.stderr)

    def test_normalised_address_is_passed_on(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_tcp_addr="tcp://1.TCP.ngrok.io:12345/")
        self.assertEqual(self.ngrok_lines(proc), [
            f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 "
            "--remote-addr=1.tcp.ngrok.io:12345 --log stdout"])
        self.assertNotIn("[ERROR]", proc.stdout)

    def test_wrong_address_is_not_handed_to_ngrok(self) -> None:
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, ngrok_tcp_addr="x; touch /tmp/woow-x")
        self.assertEqual(self.ngrok_lines(proc),
                         [f"tcp 127.0.0.1:{broker.port} --upstream-proxy-protocol=2 --log stdout"],
                         proc.stdout + proc.stderr)
        self.assertIn("[ERROR] 'ngrok_tcp_addr'", proc.stdout)
        self.assertNotIn("remote-addr", proc.stdout)

    def test_schema_stays_optional_text(self) -> None:
        import yaml
        config = yaml.safe_load((ROOT / "emqx/config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(config["schema"]["ngrok_tcp_addr"], "str?")
        self.assertEqual(config["options"]["ngrok_tcp_addr"], "")


class RefusedTunnelTest(NgrokHarness):
    def test_without_authentication_the_tunnel_stays_closed(self) -> None:
        broker = self.broker(OPEN)
        proc = self.run_service(broker.port, rounds=3)
        self.assertEqual(self.ngrok_lines(proc), [])
        errors = [l for l in proc.stdout.splitlines() if l.startswith("[ERROR]")]
        self.assertEqual(len(errors), 1, "explained once, not every round: " + proc.stdout)
        self.assertIn("Authentication", errors[0])
        self.assertEqual(broker.seen[0]["after"], b"\xe0\x00", "an accepted check disconnects")

    def test_a_username_without_password_check_is_not_enough(self) -> None:
        broker = self.broker(USERNAME_ONLY)
        proc = self.run_service(broker.port)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertIn("Authentication", proc.stdout)

    def test_unreachable_listener_is_retried_soon(self) -> None:
        proc = self.run_service(self.free_port(), rounds=2)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertIn("[WARNING]", proc.stdout)
        self.assertIn("SLEEP 5", proc.stdout)

    def test_listener_without_mqtt_answer_is_not_trusted(self) -> None:
        broker = self.broker(SILENT)
        proc = self.run_service(broker.port)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertIn("[ERROR]", proc.stdout)

    def test_tunnel_stops_when_authentication_goes_away(self) -> None:
        calls = []

        def policy(username):
            calls.append(username)
            return SECURE(username) if len(calls) <= 2 else 0

        broker = self.broker(policy)
        proc = self.run_service(broker.port, rounds=3)
        self.assertEqual(len(self.ngrok_lines(proc)), 1, proc.stdout)
        # Stopped in round 2, not just when the service exits: round 3 has no
        # tunnel left to stop.
        self.assertEqual(proc.stdout.count("[ERROR] 停止 ngrok 通道"), 1, proc.stdout)

    def test_no_answer_to_the_credentials_check_is_not_trusted(self) -> None:
        broker = self.broker(lambda username: 5 if username is None else None)
        proc = self.run_service(broker.port)
        self.assertEqual(self.ngrok_lines(proc), [])
        self.assertEqual(len(broker.seen), 2)
        self.assertIn("[ERROR]", proc.stdout)


class VerdictTest(NgrokHarness):
    """Only CONNACK 4 (bad username or password) and 5 (not authorized) mean that EMQX checked the
    credentials. 0 lets the client in; 1 (protocol version), 2 (client id) and 3 (server unavailable)
    come from checks that do not run authentication. Anything but 4 or 5 on either probe, a broken
    answer or one that comes too late keeps the tunnel closed (fail closed)."""

    def test_codes_0_to_5_on_the_probe_without_a_username(self) -> None:
        for code in range(6):
            with self.subTest(code=code):
                broker = self.broker(lambda username, code=code: code if username is None else 4)
                proc = self.run_service(broker.port)
                opened = bool(self.ngrok_lines(proc))
                self.assertEqual(opened, code in (4, 5), proc.stdout)
                self.assertEqual(len(broker.seen), 2 if code in (4, 5) else 1)
                if not opened:
                    self.assertEqual(len([l for l in proc.stdout.splitlines() if l.startswith("[ERROR]")]), 1,
                                     proc.stdout)

    def test_codes_0_to_5_on_the_probe_with_made_up_credentials(self) -> None:
        for code in range(6):
            with self.subTest(code=code):
                broker = self.broker(lambda username, code=code: 5 if username is None else code)
                proc = self.run_service(broker.port)
                self.assertEqual(bool(self.ngrok_lines(proc)), code in (4, 5), proc.stdout)
                self.assertEqual(len(broker.seen), 2)

    def test_a_refusal_that_is_not_about_credentials_says_so(self) -> None:
        for code in (1, 2, 3, 0x87):
            with self.subTest(code=code):
                broker = self.broker(lambda username, code=code: code)
                proc = self.run_service(broker.port)
                self.assertEqual(self.ngrok_lines(proc), [])
                errors = [l for l in proc.stdout.splitlines() if l.startswith("[ERROR]")]
                self.assertEqual(len(errors), 1, proc.stdout)
                self.assertIn(f"代碼 {code} ", errors[0])

    def test_broken_or_late_answers_keep_the_tunnel_closed(self) -> None:
        answers = {
            "closed without an answer": b"",
            "half a CONNACK": b"\x20\x02",
            "not a CONNACK": b"\x30\x02\x00\x05",
            "wrong length": b"\x20\x03\x00\x05",
            "session present": b"\x20\x02\x01\x05",
            "too late": ("late", 3, 5),  # WOOW_EMQX_PROBE_TIMEOUT is 2 s here
        }
        for probe in ("without a username", "with made-up credentials"):
            for label, answer in answers.items():
                with self.subTest(probe=probe, answer=label):
                    if probe == "without a username":
                        policy = lambda username, answer=answer: answer if username is None else 4
                    else:
                        policy = lambda username, answer=answer: 5 if username is None else answer
                    broker = self.broker(policy)
                    proc = self.run_service(broker.port)
                    self.assertEqual(self.ngrok_lines(proc), [], proc.stdout)
                    self.assertIn("[ERROR]", proc.stdout)

    def test_a_running_tunnel_stops_when_the_answer_is_no_longer_an_auth_verdict(self) -> None:
        for later in (3, 0, None):
            with self.subTest(later=later):
                calls = []

                def policy(username, later=later):
                    calls.append(username)
                    return SECURE(username) if len(calls) <= 2 else later

                broker = self.broker(policy)
                proc = self.run_service(broker.port, rounds=2)
                self.assertEqual(len(self.ngrok_lines(proc)), 1, proc.stdout)
                self.assertEqual(proc.stdout.count("[ERROR] 停止 ngrok 通道"), 1, proc.stdout)

    def test_default_intervals(self) -> None:
        # While the tunnel runs it is checked every 30 s; while it waits for authentication, every 60 s.
        broker = self.broker(SECURE)
        proc = self.run_service(broker.port, rounds=2, default_intervals=True)
        self.assertEqual(len(self.ngrok_lines(proc)), 1, proc.stdout)
        self.assertEqual([l for l in proc.stdout.splitlines() if l.startswith("SLEEP ")], ["SLEEP 30"])
        broker = self.broker(OPEN)
        proc = self.run_service(broker.port, rounds=2, default_intervals=True)
        self.assertEqual([l for l in proc.stdout.splitlines() if l.startswith("SLEEP ")], ["SLEEP 60"])


if __name__ == "__main__":
    unittest.main()
