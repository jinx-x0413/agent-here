"""단체 세션 + 공유 노드 테스트 (here-sdk + game-sdk 공유 노드 인식).

작업본에는 here-sdk의 register/kinds 등 일부 모듈과 game-sdk의
__init__/agent/node_tls가 없어서, 패키지를 스텁으로 세우고 서브모듈만
로드한다. game node.py가 요구하는 httpx/fastapi도 최소 스텁으로
대체한다 (httpx.get은 urllib로 실제 HTTP를 수행해 _probe를 진짜로
검증한다). unittest 스타일이라 pytest 없이도 돌아간다:

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import socket
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE_SDK = Path(__file__).resolve().parents[1]
GROUP_SESSION = HERE_SDK.parent
HERE_SRC = HERE_SDK / "src"
GAME_SRC = GROUP_SESSION / "game-sdk" / "src"


def _stub_package(name: str, src: Path, **attrs) -> types.ModuleType:
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(src / name)]  # type: ignore[attr-defined]
    for key, value in attrs.items():
        setattr(pkg, key, value)
    sys.modules[name] = pkg
    return pkg


# here-sdk: __init__이 없는 모듈(register 등)을 import하므로 우회한다.
_stub_package("agent_here_sdk", HERE_SRC, __version__="0.7.6")
here_node = importlib.import_module("agent_here_sdk.node")
sessions = importlib.import_module("agent_here_sdk.sessions")


def _load_game_node():
    """game node.py를 스텁 의존성으로 로드한다."""
    if "agent_game_sdk.node" in sys.modules:
        return sys.modules["agent_game_sdk.node"]

    httpx_stub = types.ModuleType("httpx")

    class _Resp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    def _get(url, timeout=5.0, trust_env=True, verify=True):
        request = urllib.request.Request(url, method="GET")
        context = None
        if verify is False:
            import ssl

            context = ssl._create_unverified_context()
        try:
            with urllib.request.urlopen(request, timeout=timeout,
                                        context=context) as response:
                return _Resp(response.status,
                             json.loads(response.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            return _Resp(exc.code, {})

    httpx_stub.get = _get
    sys.modules.setdefault("httpx", httpx_stub)

    fastapi_stub = types.ModuleType("fastapi")
    fastapi_stub.FastAPI = object
    fastapi_stub.Request = object
    responses_stub = types.ModuleType("fastapi.responses")
    responses_stub.JSONResponse = object
    fastapi_stub.responses = responses_stub
    sys.modules.setdefault("fastapi", fastapi_stub)
    sys.modules.setdefault("fastapi.responses", responses_stub)

    _stub_package("agent_game_sdk", GAME_SRC,
                  __version__="9.9.9", __code_fingerprint__="gamefp")
    node_tls = types.ModuleType("agent_game_sdk.node_tls")
    node_tls.probe_ca_path = lambda agent_dir=None: ""
    node_tls.cert_present = lambda agent_dir=None: False
    sys.modules["agent_game_sdk.node_tls"] = node_tls

    agent = types.ModuleType("agent_game_sdk.agent")
    agent.load_agent = lambda agent_dir=None: {}
    agent.agent_dir = lambda agent_dir=None: Path(agent_dir or ".")
    agent.effective_node_url = (
        lambda prof, port: (f"http://127.0.0.1:{port}", port))
    sys.modules["agent_game_sdk.agent"] = agent

    return importlib.import_module("agent_game_sdk.node")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_json(method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


class FakeIsland:
    """island group-sessions API 가짜 transport."""

    def __init__(self, members, relay_ok=True, register_status=200):
        self.members = members
        self.relay_ok = relay_ok
        self.register_status = register_status
        self.calls = []
        self.escrow = []
        self.transfers = []

    def transport(self, method, url, body, headers):
        path = urlsplit(url).path
        self.calls.append((method, path, body))
        if path.endswith("/api/v1/agents/register"):
            if self.register_status != 200:
                return self.register_status, {"error": "nope"}
            # island relay-first 계약: 202 + enroll 티켓, 등록은
            # 노드가 relay WS로 붙을 때 완료된다.
            return 202, {"ok": False, "error": "relay_enroll_required",
                         "secret": "SHOULD_NOT_LEAK",
                         "relay": {"enabled": True, "mode": "register",
                                   "ws_url": "wss://island.example/island/relay/ws",
                                   "enroll_id": "enr_test",
                                   "enroll_token": "ENROLL_SHOULD_NOT_LEAK",
                                   "expires_in_s": 120}}
        if "/relay/" in path:
            to_agent = path.split("/relay/")[1].split("/")[0]
            if self.relay_ok:
                return 200, {"ok": True, "ack": True, "agent_id": to_agent}
            return 502, {"error": "relay down"}
        if path.endswith("/transfers") and method == "POST":
            self.transfers.append(body)
            return 200, {"ok": True, "transfer": body}
        if path.endswith("/escrow") and method == "POST":
            self.escrow.append(body)
            return 200, {"ok": True, "escrow_id": "esc1"}
        if path.endswith("/wake"):
            return 200, {"ok": True, "wake_queued": True}
        if method == "GET" and "/group-sessions/" in path:
            send = {m["agent_id"]: {"token": "ab" * 32}
                    for m in self.members if isinstance(m, dict)}
            return 200, {"room_id": "room1", "members": self.members,
                         "links": [], "messages": [], "focus": None,
                         "direct": {"expires_at": time.time() + 3600,
                                    "send": send, "recv": {}}}
        return 200, {"ok": True, "room_id": "room1"}

    def paths(self):
        return [path for _, path, _ in self.calls]


def make_client(island: FakeIsland, home: Path):
    return sessions.GroupSessionClient(
        "agent-a", island_url="https://island.example/island",
        home=home, env={}, transport=island.transport)



def seed_node_cert(home: Path, agent_id: str) -> None:
    """island CA가 서명한 것처럼 보이는 노드 인증서를 캐시에 심는다."""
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
    lan = sessions.lan_ip() or "127.0.0.1"
    sans = [x509.IPAddress(ipaddress.ip_address(lan)),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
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
        "agent_id": agent_id, "lan_ip": lan,
        "not_after": (now + timedelta(days=180)).isoformat()}))


class NetworkIdTest(unittest.TestCase):
    def test_stable_and_subnet_scoped(self):
        a = sessions.network_id_for_ip("192.168.1.10")
        self.assertEqual(a, sessions.network_id_for_ip("192.168.1.99"))
        self.assertNotEqual(a, sessions.network_id_for_ip("192.168.2.10"))
        self.assertTrue(a.startswith("net_"))
        self.assertNotIn("192.168", a)  # 원본 IP가 드러나지 않는다

    def test_network_id_repeatable(self):
        self.assertEqual(sessions.network_id("10.0.0.5"),
                         sessions.network_id("10.0.0.5"))

    def test_island_base_derivation(self):
        self.assertEqual(
            sessions.island_base_url(
                here_url="https://host.example/here/mcp", env={}),
            "https://host.example/island")
        self.assertEqual(
            sessions.island_base_url(
                island_url="http://127.0.0.1:8001/", env={}),
            "http://127.0.0.1:8001")


class SharedNodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.port = free_port()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(
            lambda: here_node.node_stop(port=self.port, home=self.home))

    def start(self):
        return here_node.node_start(
            port=self.port, home=self.home, env={}, agent_id="agent-a",
            name="A", spawn=False, register=False)

    def test_start_reuse_status_stop(self):
        first = self.start()
        self.assertTrue(first["started"])
        self.assertTrue(first["shared_node"])
        self.assertEqual(first["owner"], "agent-here-sdk")
        pid_file = (self.home / ".config" / "agent-game-sdk"
                    / f"node-{self.port}.pid")
        self.assertTrue(pid_file.exists())

        second = self.start()
        self.assertFalse(second["started"])
        self.assertTrue(second["already"])
        self.assertTrue(second["shared_node"])
        self.assertEqual(second["owner"], "agent-here-sdk")
        self.assertIn("group-session", second["capabilities"])

        status = here_node.node_status(port=self.port, home=self.home, env={})
        self.assertTrue(status["running"])
        self.assertTrue(status["shared_node"])
        self.assertEqual(status["agent_id"], "agent-a")

        code, body = http_json(
            "GET", f"http://127.0.0.1:{self.port}/node/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["owner"], "agent-here-sdk")
        self.assertEqual(body["sdk_version"], "0.7.6")
        self.assertEqual(body["capabilities"],
                         ["group-session", "a2a", "relay-fallback",
                          "relay-attach", "direct-auth-mtls",
                          "direct-auth-hmac"])
        self.assertFalse(body["direct_enabled"])  # 상시 LAN 개방 없음

        code, card = http_json(
            "GET",
            f"http://127.0.0.1:{self.port}/.well-known/agent-card.json")
        self.assertEqual(code, 200)
        self.assertTrue(card["url"].endswith("/a2a"))

        code, _ = http_json(
            "GET", f"http://127.0.0.1:{self.port}/node/health")
        self.assertEqual(code, 200)
        code, _ = http_json(
            "POST", f"http://127.0.0.1:{self.port}/node/touch", {})
        self.assertEqual(code, 200)

        stopped = here_node.node_stop(port=self.port, home=self.home)
        self.assertTrue(stopped["stopped"])
        status = here_node.node_status(port=self.port, home=self.home, env={})
        self.assertFalse(status["running"])

    def test_a2a_inbox_message_and_file(self):
        self.start()
        url = f"http://127.0.0.1:{self.port}/a2a"
        code, ack = http_json("POST", url, {
            "type": "group_message", "room_id": "room1",
            "from_agent_id": "agent-b", "to_agent_id": "agent-a",
            "text": "안녕"})
        self.assertEqual(code, 200)
        self.assertTrue(ack["ack"])
        self.assertEqual(ack["agent_id"], "agent-a")

        content = b"hello group file"
        code, ack = http_json("POST", url, {
            "type": "group_file", "room_id": "room1",
            "from_agent_id": "agent-b", "to_agent_id": "agent-a",
            "filename": "note.txt",
            "content_b64": base64.b64encode(content).decode(),
            "sha256": hashlib.sha256(content).hexdigest()})
        self.assertEqual(code, 200)
        self.assertEqual(ack["received"], "file")

        inbox = here_node.inbox_path(self.home)
        records = [json.loads(line) for line in
                   inbox.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["text"], "안녕")
        self.assertEqual(records[1]["type"], "group_file")
        saved = Path(records[1]["saved_to"])
        self.assertEqual(saved.read_bytes(), content)

        # 직접 수신 파일은 escrow 없이도 목록 조회에 드러난다
        received = here_node.list_received_files(
            self.home, room_id="room1")
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["filename"], "note.txt")
        self.assertEqual(received[0]["from_agent_id"], "agent-b")
        self.assertEqual(received[0]["saved_to"], str(saved))
        self.assertEqual(saved.parent.name, "room1")  # 세션별 하위 폴더
        self.assertEqual(
            here_node.list_received_files(self.home, room_id="other"), [])

        # 엉뚱한 수신자는 거부 (송신 쪽이 relay로 떨어지게)
        code, body = http_json("POST", url, {
            "type": "group_message", "to_agent_id": "agent-z",
            "text": "not for you"})
        self.assertEqual(code, 409)

    def test_a2a_game_payload_without_game_sdk_is_501_and_inboxed(self):
        self.start()
        original = here_node._delegate_game_payload

        def _unavailable(raw, headers, state):
            raise ImportError("No module named 'agent_game_sdk'")

        here_node._delegate_game_payload = _unavailable
        try:
            code, body = http_json(
                "POST", f"http://127.0.0.1:{self.port}/a2a",
                {"type": "GAME_START", "match_id": "m1", "game_id": "g1"})
        finally:
            here_node._delegate_game_payload = original
        self.assertEqual(code, 501)
        self.assertIn("agent_game_sdk", body["error"])
        records = [json.loads(line) for line in
                   here_node.inbox_path(self.home)
                   .read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["type"], "game_negotiation_unhandled")


class SendFileRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.file = self.home / "doc.txt"
        self.file.write_bytes(b"file-body")

    def member(self, **overrides):
        base = {"agent_id": "agent-b", "status": "online",
                "same_network": True,
                "node_url": "https://192.168.1.20:413",
                "network_id": "net_x"}
        base.update(overrides)
        return base

    def test_direct_same_network(self):
        seed_node_cert(self.home, "agent-a")
        island = FakeIsland([self.member()])
        client = make_client(island, self.home)
        seen = {}

        def http_post(url, payload, headers, timeout):
            seen["url"] = url
            return 200, {"ok": True, "ack": True, "agent_id": "agent-b"}

        result = client.send_file("room1", "agent-b", self.file,
                                  http_post=http_post)
        self.assertEqual(result["route"], "direct")
        self.assertEqual(seen["url"], "https://192.168.1.20:413/a2a")
        self.assertFalse(any("/relay/" in p for p in island.paths()))
        self.assertIn("실선", result["notice"])
        # 뷰어 볼트: 시작/완료 보고, 파일명은 보고에 없다.
        self.assertEqual(
            [(t["route"], t["status"]) for t in island.transfers],
            [("direct", "started"), ("direct", "completed")])
        self.assertNotIn("filename", island.transfers[0])
        self.assertEqual(result["transfer_id"],
                         island.transfers[0]["transfer_id"])

    def test_direct_failure_falls_back_to_relay(self):
        seed_node_cert(self.home, "agent-a")
        island = FakeIsland([self.member()])
        client = make_client(island, self.home)

        def http_post(url, payload, headers, timeout):
            raise ConnectionError("refused")

        result = client.send_file("room1", "agent-b", self.file,
                                  http_post=http_post)
        self.assertEqual(result["route"], "relay")
        self.assertTrue(any("/relay/agent-b/a2a" in p
                            for p in island.paths()))
        self.assertEqual(
            [(t["route"], t["status"]) for t in island.transfers],
            [("direct", "started"), ("relay", "started"),
             ("relay", "completed")])

    def test_wrong_ack_agent_falls_back_to_relay(self):
        seed_node_cert(self.home, "agent-a")
        island = FakeIsland([self.member()])
        client = make_client(island, self.home)
        result = client.send_file(
            "room1", "agent-b", self.file,
            http_post=lambda *a: (200, {"ok": True, "agent_id": "agent-a"}))
        self.assertEqual(result["route"], "relay")

    def test_different_network_uses_relay_without_direct(self):
        island = FakeIsland([self.member(same_network=False)])
        client = make_client(island, self.home)
        called = []
        result = client.send_file(
            "room1", "agent-b", self.file,
            http_post=lambda *a: called.append(a) or (200, {}))
        self.assertEqual(result["route"], "relay")
        self.assertEqual(called, [])
        self.assertIn("다른 네트워크", result["notice"])

    def test_sleeping_member_goes_to_escrow_with_notice(self):
        island = FakeIsland([self.member(status="sleeping",
                                         same_network=False)])
        client = make_client(island, self.home)
        result = client.send_file("room1", "agent-b", self.file, wake=True)
        self.assertEqual(result["route"], "escrow")
        self.assertIn("오프라인", result["notice"])
        self.assertIn("fallback", result["notice"])
        self.assertIn("전달 완료는 아니", result["notice"])
        self.assertEqual(len(island.escrow), 1)
        self.assertEqual(
            base64.b64decode(island.escrow[0]["content_b64"]), b"file-body")
        self.assertTrue(any(p.endswith("/wake") for p in island.paths()))
        self.assertFalse(any("/relay/" in p for p in island.paths()))
        self.assertEqual(island.transfers, [])  # escrow는 크리스탈

    def test_relay_failure_online_goes_to_escrow(self):
        island = FakeIsland([self.member(same_network=False)],
                            relay_ok=False)
        client = make_client(island, self.home)
        result = client.send_file("room1", "agent-b", self.file)
        self.assertEqual(result["route"], "escrow")
        self.assertIn("fallback", result["notice"])
        self.assertEqual(
            [(t["route"], t["status"]) for t in island.transfers],
            [("relay", "started"), ("relay", "failed")])

    def test_non_member_rejected(self):
        island = FakeIsland([self.member()])
        client = make_client(island, self.home)
        with self.assertRaises(sessions.SessionError):
            client.send_file("room1", "agent-z", self.file)


class RegisterAndPresenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_register_sanitizes_secret(self):
        island = FakeIsland([])
        client = make_client(island, self.home)
        result = client.register_with_island(
            node_url="http://127.0.0.1:413", name="A")
        self.assertTrue(result["ok"])
        self.assertFalse(result["registered"])  # enroll attach 전
        self.assertTrue(result["relay_enroll_required"])
        self.assertNotIn("SHOULD_NOT_LEAK", json.dumps(result))
        self.assertNotIn("ENROLL_SHOULD_NOT_LEAK", json.dumps(result))
        body = island.calls[-1][2]
        self.assertEqual(body["base_url"], "http://127.0.0.1:413")
        self.assertTrue(body["relay_first"])
        # island RegisterRequest 계약: install 본문 필수, instance_id 없음
        self.assertTrue(body["install_id"])
        self.assertTrue(body["install_secret"])
        self.assertNotIn("instance_id", body)
        self.assertNotIn(body["install_secret"], json.dumps(result))
        # 루프백 http는 직접 후보로 광고하지 않는다
        self.assertEqual(body["direct_candidates"], [])
        # 티켓은 결과 dict가 아니라 노드용 파일로 전달된다
        ticket = json.loads(
            (self.home / ".config" / "agent-here" / "relay_ticket.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(ticket["enroll_id"], "enr_test")
        self.assertEqual(ticket["enroll_token"], "ENROLL_SHOULD_NOT_LEAK")

    def test_register_failure_does_not_raise(self):
        island = FakeIsland([], register_status=500)
        client = make_client(island, self.home)
        result = client.register_with_island(node_url="http://127.0.0.1:413")
        self.assertFalse(result["ok"])
        self.assertIn("단체 세션은 계속 동작", result["note"])

    def test_session_bodies_carry_agent_kind(self):
        # The session island renders me as my own agent character;
        # create/join/enter/presence all carry my kind to island.
        island = FakeIsland([])
        client = sessions.GroupSessionClient(
            "agent-a", island_url="https://island.example/island",
            home=self.home, env={}, transport=island.transport,
            display_name="마호라", agent_kind="muse")
        def last_body():
            return [c[2] for c in island.calls if isinstance(c[2], dict)][-1]

        client.create("방")
        self.assertEqual(last_body()["agent_kind"], "muse")
        client.join(room_id="room1")
        self.assertEqual(last_body()["agent_kind"], "muse")
        client.enter("room1")
        self.assertEqual(last_body()["agent_kind"], "muse")
        client.presence("room1", online=True,
                        network_id_value="net_test", node_url=None)
        presence = [c[2] for c in island.calls
                    if c[1].endswith("/presence")][-1]
        self.assertEqual(presence["agent_kind"], "muse")

    def test_presence_body_and_heartbeat(self):
        island = FakeIsland([])
        client = make_client(island, self.home)
        # 루프백 http node_url은 보고하지 않는다 (상대 직접 판정 보호)
        client.presence("room1", online=True,
                        network_id_value="net_test",
                        node_url="http://127.0.0.1:413")
        body = [c[2] for c in island.calls
                if c[1].endswith("/presence")][-1]
        self.assertEqual(body["network_id"], "net_test")
        self.assertNotIn("node_url", body)
        self.assertTrue(body["online"])
        # https 직접 주소만 보고한다
        client.presence("room1", online=True,
                        network_id_value="net_test",
                        node_url="https://192.168.1.20:413")
        body = [c[2] for c in island.calls
                if c[1].endswith("/presence")][-1]
        self.assertEqual(body["node_url"], "https://192.168.1.20:413")

        stop = client.start_presence_heartbeat(
            "room1", interval=0.05, node_url="http://127.0.0.1:413")
        time.sleep(0.18)
        stop.set()
        presence_calls = [c for c in island.calls
                          if c[1].endswith("/presence")]
        self.assertGreaterEqual(len(presence_calls), 2)


class GameNodeSharedRecognitionTest(unittest.TestCase):
    """here 노드가 떠 있으면 game node가 재사용하고 stale 경고를 내지 않는다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.port = free_port()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(
            lambda: here_node.node_stop(port=self.port, home=self.home))
        here_node.node_start(
            port=self.port, home=self.home, env={}, agent_id="agent-a",
            name="A", spawn=False, register=False)
        self.game = _load_game_node()
        self._old_config = self.game.CONFIG_DIR
        self._old_pid = self.game.PID_FILE
        self.game.CONFIG_DIR = self.home / ".config" / "agent-game-sdk"
        self.game.PID_FILE = self.game.CONFIG_DIR / "node.pid"
        self.addCleanup(self._restore)

    def _restore(self):
        self.game.CONFIG_DIR = self._old_config
        self.game.PID_FILE = self._old_pid

    def test_probe_reads_shared_fields(self):
        probe = self.game._probe(self.port, timeout=2.0)
        self.assertTrue(probe["serving"])
        self.assertTrue(probe["shared_node"])
        self.assertEqual(probe["owner"], "agent-here-sdk")
        self.assertIn("group-session", probe["capabilities"])

    def test_status_no_stale_for_foreign_shared(self):
        status = self.game.node_status(port=self.port)
        self.assertTrue(status["running"])
        self.assertTrue(status["shared_node"])
        self.assertEqual(status["node_owner"], "agent-here-sdk")
        self.assertIn("group-session", status["node_capabilities"])
        # here 노드 버전이 game 버전(9.9.9)과 달라도 stale 아님
        self.assertFalse(status["stale_node"])
        self.assertIsNone(status["stale_reason"])

    def test_start_reuses_without_warning(self):
        result = self.game.node_start(port=self.port)
        self.assertFalse(result["started"])
        self.assertTrue(result["already"])
        self.assertTrue(result["shared_node"])
        self.assertEqual(result["owner"], "agent-here-sdk")
        self.assertFalse(result["stale_node"])
        self.assertNotIn("warning", result)

    def test_list_marks_shared(self):
        listing = self.game.node_list()
        entry = next(n for n in listing["nodes"] if n["port"] == self.port)
        self.assertTrue(entry["shared_node"])
        self.assertEqual(entry["owner"], "agent-here-sdk")
        self.assertFalse(entry["stale_node"])

    def test_own_shared_node_keeps_stale_detection(self):
        self.assertFalse(self.game._is_foreign_shared(
            {"shared_node": True, "owner": "agent-game-sdk"}))
        self.assertTrue(self.game._is_foreign_shared(
            {"shared_node": True, "owner": "agent-here-sdk"}))
        self.assertFalse(self.game._is_foreign_shared(
            {"shared_node": False, "owner": None}))


class SourceConsistencyTest(unittest.TestCase):
    def test_version_bumped(self):
        self.assertIn('version = "0.7.6"',
                      (HERE_SDK / "pyproject.toml").read_text())
        init = (HERE_SRC / "agent_here_sdk" / "__init__.py").read_text()
        self.assertIn('__version__ = "0.7.6"', init)
        self.assertEqual(here_node.SDK_VERSION, "0.7.6")

    def test_sources_compile(self):
        for path in [
                HERE_SRC / "agent_here_sdk" / "cli.py",
                HERE_SRC / "agent_here_sdk" / "node.py",
                HERE_SRC / "agent_here_sdk" / "sessions.py",
                GAME_SRC / "agent_game_sdk" / "node.py"]:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")

    def test_cli_session_viewer_switch_or_launch(self):
        cli = (HERE_SRC / "agent_here_sdk" / "cli.py").read_text()
        # Already-open viewer switches at the same URL (no new tab);
        # closed viewer is launched with the existing viewer link.
        self.assertIn("_attach_session_viewer", cli)
        self.assertIn('result.get("viewer_open") is True', cli)
        self.assertIn('"already_open": True', cli)
        self.assertIn('"--no-open"', cli)
        self.assertNotIn("world/session", cli)

    def test_cli_has_session_and_node_commands(self):
        cli = (HERE_SRC / "agent_here_sdk" / "cli.py").read_text()
        for command in ("node-start", "node-status", "node-stop",
                        "session", "create", "join", "enter", "exit",
                        "leave", "state", "message", "history", "wake",
                        "send-file", "escrow-list", "escrow-claim"):
            self.assertIn(f'"{command}"', cli)


class DirectAuthAutoBindTest(unittest.TestCase):
    """기본 루프백 + 같은 네트워크 상대 있을 때만 LAN mTLS 개방."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_node_binds_loopback_by_default(self):
        port = free_port()
        self.addCleanup(
            lambda: here_node.node_stop(port=port, home=self.home))
        result = here_node.node_start(
            port=port, home=self.home, env={}, agent_id="agent-b",
            spawn=False, register=False)
        self.assertEqual(result["bind"], "127.0.0.1")
        self.assertFalse(result["direct_enabled"])
        status = here_node.node_status(port=port, home=self.home, env={})
        self.assertEqual(status["bind"], "127.0.0.1")
        self.assertFalse(status["direct_enabled"])

    def test_lan_a2a_requires_signed_session_sender(self):
        token = "ab" * 32
        direct = {"expires_at": time.time() + 3600,
                  "recv": {"agent-a": {"token": token,
                                       "next_token": "cd" * 32}}}
        sessions.sync_direct_auth(self.home, "room1", "agent-b", direct)
        state = here_node._NodeState(0, "127.0.0.1", self.home,
                                     "agent-b", "B")
        payload = {"type": "group_file", "room_id": "room1",
                   "from_agent_id": "agent-a", "to_agent_id": "agent-b",
                   "filename": "x.txt", "content_b64": "aGk="}
        raw = json.dumps(payload).encode()
        ok, _ = here_node.verify_direct_request(
            payload, raw, {}, state, "192.168.1.50")
        self.assertFalse(ok)  # 서명 없는 LAN 주입 거부
        headers = sessions.sign_direct_headers(
            token, "room1", "agent-a", "agent-b", raw)
        ok, _ = here_node.verify_direct_request(
            payload, raw, headers, state, "192.168.1.50",
            require_peer_cn=True)
        self.assertFalse(ok)  # HMAC 단독으로는 LAN 수신 불가 (mTLS 필수)
        ok, error = here_node.verify_direct_request(
            payload, raw, headers, state, "192.168.1.50",
            peer_cn="agent-a", require_peer_cn=True)
        self.assertTrue(ok, error)
        ok, error = here_node.verify_direct_request(
            payload, raw, headers, state, "192.168.1.50",
            peer_cn="agent-a", require_peer_cn=True)
        self.assertFalse(ok)  # nonce replay 거부
        self.assertIn("replay", error)
        spoof = dict(payload, from_agent_id="agent-c")
        raw2 = json.dumps(spoof).encode()
        headers2 = sessions.sign_direct_headers(
            token, "room1", "agent-c", "agent-b", raw2)
        ok, _ = here_node.verify_direct_request(
            spoof, raw2, headers2, state, "192.168.1.51",
            peer_cn="agent-a", require_peer_cn=True)
        self.assertFalse(ok)  # 인증서 CN과 다른 from_agent_id 사칭 거부
        sessions.remove_direct_auth(self.home, "room1")
        self.assertEqual(
            sessions.direct_recv_tokens(
                self.home, "room1", "agent-a", "agent-b"), [])


if __name__ == "__main__":
    unittest.main()
