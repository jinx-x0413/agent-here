"""OS 자동 감지 + WSL NAT 자동 포워딩 단위 테스트.

실제 Windows 실행(powershell interop/방화벽)은 이 환경에서 검증할
수 없어 가짜 runner/Popen으로 계약만 확인한다.
"""
from __future__ import annotations

import json
import socket
import tempfile
import time
import unittest
from pathlib import Path

from agent_here_sdk import hostnet
from agent_here_sdk import node as here_node
from agent_here_sdk import sessions
from agent_here_sdk.transport import CredentialManager


def seed_cert(home: Path, agent_id: str, san_ips: list[str]) -> None:
    import ipaddress
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
          .public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(days=1))
          .not_valid_after(now + timedelta(days=365))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                         critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sans = [x509.IPAddress(ipaddress.ip_address(ip)) for ip in san_ips]
    sans += [x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
             x509.DNSName("localhost")]
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, agent_id)]))
            .issuer_name(ca_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=180))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                           critical=True)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH,
                 ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    directory = home / ".config" / "agent-here" / "tls"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "node.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    (directory / "node.crt").write_bytes(
        leaf.public_bytes(serialization.Encoding.PEM)
        + ca.public_bytes(serialization.Encoding.PEM))
    (directory / "node.ca.pem").write_bytes(
        ca.public_bytes(serialization.Encoding.PEM))
    (directory / "node.meta.json").write_text(json.dumps({
        "agent_id": agent_id, "lan_ip": san_ips[0], "san_ips": san_ips,
        "not_after": (now + timedelta(days=180)).isoformat()}))


class DetectTest(unittest.TestCase):
    def tearDown(self):
        hostnet.clear_discovery_cache()

    def test_is_wsl(self):
        self.assertTrue(hostnet.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}))
        self.assertTrue(hostnet.is_wsl(
            {}, osrelease="5.15.0-microsoft-standard-WSL2"))
        self.assertFalse(hostnet.is_wsl(
            {}, osrelease="6.8.0-generic", proc_version="Linux version 6.8"))

    def test_parse_windows_lan_ips(self):
        output = "\n".join([
            "vEthernet (WSL)|172.20.0.1",
            "Ethernet|192.168.1.20",
            "Wi-Fi|169.254.3.4,192.168.1.21",
            "Loopback Pseudo-Interface 1|127.0.0.1",
        ])
        self.assertEqual(hostnet.parse_windows_lan_ips(output),
                         ["192.168.1.20", "192.168.1.21"])

    def test_windows_host_lan_ip_runner(self):
        def runner(argv, timeout):
            self.assertIn("-NoProfile", argv)
            self.assertNotIn("netsh", " ".join(argv))
            return "Ethernet|192.168.1.20\n"

        ip, error = hostnet.windows_host_lan_ip(
            runner=runner, use_cache=False)
        self.assertEqual(ip, "192.168.1.20")
        self.assertIsNone(error)

        def failing(argv, timeout):
            raise RuntimeError("interop unavailable")

        ip, error = hostnet.windows_host_lan_ip(
            runner=failing, use_cache=False)
        self.assertIsNone(ip)
        self.assertIn("실패", error)

    def test_detect_native_mirrored_nat(self):
        native = hostnet.detect_host_network("192.168.1.20", env={})
        self.assertEqual(native.kind, "native")
        self.assertEqual(native.advertised_ip, "192.168.1.20")
        self.assertFalse(native.needs_forwarder)

        env = {"WSL_DISTRO_NAME": "Ubuntu"}
        mirrored = hostnet.detect_host_network(
            "192.168.1.20", env=env, windows_ip="192.168.1.20")
        self.assertEqual(mirrored.kind, "wsl-mirrored")
        self.assertFalse(mirrored.needs_forwarder)

        nat = hostnet.detect_host_network(
            "172.20.5.5", env=env, windows_ip="192.168.1.20")
        self.assertEqual(nat.kind, "wsl-nat")
        self.assertEqual(nat.local_ip, "172.20.5.5")
        self.assertEqual(nat.advertised_ip, "192.168.1.20")
        self.assertTrue(nat.needs_forwarder)

        unknown = hostnet.detect_host_network(
            "172.20.5.5", env=env, windows_ip=None)
        self.assertEqual(unknown.kind, "wsl-nat")
        self.assertIsNone(unknown.advertised_ip)
        self.assertFalse(unknown.needs_forwarder)

    def test_manual_override_not_required_but_honored(self):
        result = hostnet.detect_host_network(
            "10.0.0.9", env={"AGENT_HERE_LAN_IP": "10.0.0.9",
                             "WSL_DISTRO_NAME": "Ubuntu"})
        self.assertEqual(result.kind, "manual")
        self.assertEqual(result.advertised_ip, "10.0.0.9")

    def test_advertised_network_id_uses_windows_subnet(self):
        original_lan = sessions.lan_ip
        original_win = hostnet.windows_host_lan_ip
        sessions.lan_ip = lambda: "172.20.5.5"
        hostnet.windows_host_lan_ip = lambda **kw: ("192.168.1.20", None)
        try:
            advertised = sessions.advertised_ip(
                env={"WSL_DISTRO_NAME": "Ubuntu"})
        finally:
            sessions.lan_ip = original_lan
            hostnet.windows_host_lan_ip = original_win
        self.assertEqual(advertised, "192.168.1.20")
        self.assertEqual(sessions.network_id(advertised),
                         sessions.network_id_for_ip("192.168.1.99"))
        self.assertNotEqual(sessions.network_id(advertised),
                            sessions.network_id_for_ip("172.20.5.5"))


class FakeProc:
    def __init__(self, returncode=None, stderr_text=""):
        self.returncode = returncode
        self.stdin = _FakeStdin()
        self.stderr = _FakeStderr(stderr_text)
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9


class _FakeStdin:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeStderr:
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


class ForwarderTest(unittest.TestCase):
    def test_command_has_no_netsh(self):
        argv = hostnet.forwarder_command(
            "192.168.1.20", 413, "172.20.5.5", 413, exe="powershell.exe")
        joined = " ".join(argv)
        self.assertNotIn("netsh", joined)
        self.assertIn("TcpListener", joined)
        self.assertEqual(argv[-4:], ["192.168.1.20", "413",
                                     "172.20.5.5", "413"])

    def test_start_dedupe_and_stop(self):
        # probe가 닿을 실제 로컬 리스너를 Windows 쪽인 척 세운다.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        procs = []

        def popen(argv, **kw):
            proc = FakeProc()
            procs.append(proc)
            return proc

        forwarder = hostnet.WindowsForwarder(
            "127.0.0.1", port, "172.20.5.5", port, popen=popen)
        self.assertTrue(forwarder.start(grace_s=2.0))
        self.assertTrue(forwarder.start())  # 중복 실행 방지
        self.assertEqual(len(procs), 1)
        forwarder.stop()
        self.assertTrue(procs[0].stdin.closed)
        self.assertFalse(forwarder.running())

    def test_start_failure_reports_relay_fallback(self):
        def popen(argv, **kw):
            return FakeProc(returncode=1, stderr_text="access denied")

        forwarder = hostnet.WindowsForwarder(
            "192.168.1.20", 413, "172.20.5.5", 413, popen=popen)
        self.assertFalse(forwarder.start(grace_s=1.0))
        self.assertIn("relay", forwarder.error)


class ReconcileWslNatTest(unittest.TestCase):
    def test_listener_forwarder_lifecycle(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        # WSL 내부 주소/Windows 주소 역할: 루프백 대역 두 개로 흉내낸다.
        seed_cert(home, "agent-b", ["127.0.0.2", "127.0.0.3"])
        state = here_node._NodeState(
            port, "127.0.0.1", home, "agent-b", "B",
            env={"WSL_DISTRO_NAME": "Ubuntu"},
            island_url="https://island.example/island")
        state.manual_direct_until = time.time() + 300

        forwarders = []

        class FakeForwarder:
            def __init__(self, listen_ip, listen_port, target_ip,
                         target_port):
                self.key = (listen_ip, listen_port, target_ip, target_port)
                self.error = None
                self.started = False
                self.stopped = False
                forwarders.append(self)

            def running(self):
                return self.started and not self.stopped

            def start(self, **kw):
                self.started = True
                return True

            def stop(self):
                self.stopped = True

        original_lan = here_node.lan_ip
        original_win = hostnet.windows_host_lan_ip
        original_fwd = hostnet.WindowsForwarder
        here_node.lan_ip = lambda: "127.0.0.2"
        hostnet.windows_host_lan_ip = lambda **kw: ("127.0.0.3", None)
        hostnet.WindowsForwarder = FakeForwarder
        try:
            info = here_node._reconcile_direct_listener(state)
            self.assertTrue(info["direct_enabled"], info)
            self.assertEqual(info["host_kind"], "wsl-nat")
            self.assertEqual(info["direct_node_url"],
                             f"https://127.0.0.3:{port}")
            self.assertTrue(info["forwarder_ok"])
            self.assertEqual(len(forwarders), 1)
            self.assertEqual(forwarders[0].key,
                             ("127.0.0.3", port, "127.0.0.2", port))
            # 다시 reconcile해도 포워더 중복 실행 없음
            here_node._reconcile_direct_listener(state)
            self.assertEqual(len(forwarders), 1)
            # 필요 없어지면 리스너와 포워더가 함께 닫힌다
            state.manual_direct_until = 0.0
            info = here_node._reconcile_direct_listener(state)
            self.assertFalse(info["direct_enabled"])
            self.assertTrue(forwarders[0].stopped)
        finally:
            here_node.lan_ip = original_lan
            hostnet.windows_host_lan_ip = original_win
            hostnet.WindowsForwarder = original_fwd
            here_node._close_direct_listener(state)

    def test_cert_san_must_cover_advertised_ip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        seed_cert(home, "agent-b", ["172.20.5.5"])
        credentials = CredentialManager(home, {})
        self.assertIsNotNone(
            credentials.cached_node_cert("agent-b", "172.20.5.5"))
        # Windows IP SAN이 없으면 캐시를 쓰지 않고 재발급 대상이다
        self.assertIsNone(credentials.cached_node_cert(
            "agent-b", "172.20.5.5", ["192.168.1.20"]))
        seed_cert(home, "agent-b", ["172.20.5.5", "192.168.1.20"])
        self.assertIsNotNone(credentials.cached_node_cert(
            "agent-b", "172.20.5.5", ["192.168.1.20"]))


if __name__ == "__main__":
    unittest.main()
