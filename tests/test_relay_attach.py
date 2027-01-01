"""relay 수신 경로 테스트: 등록 계약, WS attach dispatch, presence.

- register_with_island가 island RegisterRequest 계약(install_id +
  install_secret 본문, instance_id 없음)을 맞추고, enroll 티켓을
  결과 dict가 아닌 0600 파일로 노드에 전달하는지
- relay request 프레임이 로컬 /a2a·카드 핸들러로 dispatch되고
  ping/pong·heartbeat·registered 흐름이 도는지 (가짜 소켓)
- 직접 전송이 실패해도(같은 네트워크 판정인데 LAN 주소가 닿지 않는
  WSL NAT 같은 경우) relay attach 수신으로 파일이 닿는지
- presence가 루프백 http node_url을 보고하지 않는지
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from agent_here_sdk import node as here_node
from agent_here_sdk import relay as relay_mod
from agent_here_sdk import sessions
from agent_here_sdk.install_identity import load_install_identity
from agent_here_sdk.transport import CredentialManager, WebSocketTransport


def seed_node_cert(home: Path, agent_id: str) -> None:
    """island CA가 서명한 것처럼 보이는 노드 인증서를 캐시에 심는다.

    (test_group_sessions_sdk의 헬퍼를 복제한다 — 그 모듈을 import하면
    패키지 스텁이 설치돼 다른 테스트 수집이 깨진다.)
    """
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


def make_client(transport, home, agent_id="agent-a"):
    return sessions.GroupSessionClient(
        agent_id, island_url="https://island.example/island",
        home=home, env={}, transport=transport)


class RegisterContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.calls = []

    def test_enroll_ticket_contract_and_secret_hygiene(self):
        def transport(method, url, body, headers):
            self.calls.append((method, urlsplit(url).path, body, headers))
            return 202, {
                "ok": False, "error": "relay_enroll_required",
                "relay": {"enabled": True, "mode": "register",
                          "ws_url": "wss://island.example/island/relay/ws",
                          "enroll_id": "enr_1",
                          "enroll_token": "ticket-secret",
                          "expires_in_s": 120}}

        client = make_client(transport, self.home)
        result = client.register_with_island(
            node_url="https://192.168.1.20:413", name="A")
        body = self.calls[-1][2]
        ident = load_install_identity(self.home, {})
        self.assertEqual(body["install_id"], ident["install_id"])
        self.assertEqual(body["install_secret"], ident["install_secret"])
        self.assertNotIn("instance_id", body)
        self.assertTrue(body["relay_first"])
        self.assertEqual(body["direct_candidates"],
                         ["https://192.168.1.20:413"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["registered"])
        self.assertTrue(result["relay_enroll_required"])
        dumped = json.dumps(result)
        self.assertNotIn(ident["install_secret"], dumped)
        self.assertNotIn("ticket-secret", dumped)
        self.assertNotIn("enr_1", dumped)
        ticket_path = relay_mod.relay_ticket_path(self.home)
        ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
        self.assertEqual(ticket["enroll_id"], "enr_1")
        self.assertEqual(ticket["enroll_token"], "ticket-secret")
        if os.name == "posix":
            self.assertEqual(ticket_path.stat().st_mode & 0o777, 0o600)

    def test_direct_register_attach_ticket(self):
        def transport(method, url, body, headers):
            self.calls.append((method, urlsplit(url).path, body, headers))
            return 200, {
                "ok": True, "agent_id": "agent_island1",
                "relay": {"enabled": True, "mode": "attach",
                          "ws_url": "wss://island.example/island/relay/ws",
                          "enroll_id": "enr_2",
                          "enroll_token": "attach-secret",
                          "agent_id": "agent_island1",
                          "expires_in_s": 120}}

        client = make_client(transport, self.home)
        result = client.register_with_island(
            node_url="http://127.0.0.1:413", name="A")
        self.assertTrue(result["registered"])
        self.assertEqual(result["island_agent_id"], "agent_island1")
        self.assertNotIn("attach-secret", json.dumps(result))
        ticket = relay_mod.load_relay_ticket(self.home)
        self.assertEqual(ticket["mode"], "attach")
        self.assertEqual(ticket["island_agent_id"], "agent_island1")
        # 루프백은 직접 후보가 아니다
        self.assertEqual(self.calls[-1][2]["direct_candidates"], [])


class PresenceNodeUrlTest(unittest.TestCase):
    def test_reportable_node_url(self):
        self.assertIsNone(sessions.reportable_node_url(
            "http://127.0.0.1:413"))
        self.assertIsNone(sessions.reportable_node_url(
            "http://192.168.1.20:413"))
        self.assertIsNone(sessions.reportable_node_url(
            "https://127.0.0.1:413"))
        self.assertIsNone(sessions.reportable_node_url(None))
        self.assertEqual(
            sessions.reportable_node_url("https://192.168.1.20:413/"),
            "https://192.168.1.20:413")


class FakeConn:
    """relay 가짜 소켓: 프레임 목록을 흘리고 송신을 기록한다."""

    def __init__(self, frames, delay=0.0):
        self.frames = list(frames)
        self.delay = delay
        self.sent = []
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for frame in self.frames:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield json.dumps(frame)

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


class RelayDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.state = here_node._NodeState(
            413, "127.0.0.1", self.home, "agent-b", "B")

    def test_frames_dispatch_card_ping_file_registered(self):
        content = b"relay file body"
        payload = {
            "type": "group_file", "room_id": "room1",
            "from_agent_id": "agent-a", "to_agent_id": "agent-b",
            "filename": "note.txt",
            "content_b64": base64.b64encode(content).decode(),
            "sha256": hashlib.sha256(content).hexdigest()}
        frames = [
            {"type": "hello", "enrolling": True},
            {"type": "request", "id": "r_card", "method": "GET",
             "path": "/.well-known/agent-card.json", "query": "",
             "headers": {"accept": "application/json"}, "body": ""},
            {"type": "ping", "at": "t1"},
            {"type": "request", "id": "r_file", "method": "POST",
             "path": "/a2a", "query": "",
             "headers": {"authorization": "Bearer peer-secret",
                         "x-island-sender-agent-id": "agent-a"},
             "body": base64.b64encode(
                 json.dumps(payload).encode()).decode()},
            {"type": "registered", "ok": True,
             "agent_id": "agent_island_b"},
        ]
        conn = FakeConn(frames)
        registered = []
        reason = asyncio.run(relay_mod.serve_connection(
            conn, dispatch=here_node._relay_dispatch(self.state),
            on_registered=registered.append,
            stop_after_registered=True, heartbeat_s=None))
        self.assertEqual(reason, "registered")
        self.assertEqual(registered[0]["agent_id"], "agent_island_b")
        by_id = {f.get("id"): f for f in conn.sent if f.get("id")}
        card = json.loads(base64.b64decode(by_id["r_card"]["body"]))
        self.assertEqual(by_id["r_card"]["status"], 200)
        self.assertEqual(card["name"], "B")
        self.assertIn({"type": "pong", "at": "t1"}, conn.sent)
        ack = json.loads(base64.b64decode(by_id["r_file"]["body"]))
        self.assertEqual(by_id["r_file"]["status"], 200)
        self.assertTrue(ack["ack"])
        self.assertEqual(ack["agent_id"], "agent-b")
        records = [json.loads(line) for line in
                   here_node.inbox_path(self.home)
                   .read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["type"], "group_file")
        self.assertEqual(
            Path(records[-1]["saved_to"]).read_bytes(), content)

    def test_heartbeat_and_terminal_error(self):
        conn = FakeConn(
            [{"type": "error", "code": "invalid_enrollment"}],
            delay=0.12)
        reason = asyncio.run(relay_mod.serve_connection(
            conn, dispatch=here_node._relay_dispatch(self.state),
            heartbeat_s=0.03))
        self.assertEqual(reason, "error:invalid_enrollment")
        self.assertTrue(relay_mod.is_terminal(reason))
        self.assertIn({"type": "heartbeat", "status": "online"},
                      conn.sent)

    def test_dispatch_does_not_open_status(self):
        status, _, body = here_node.dispatch_relay_request(
            self.state, "GET", "/node/status", "", {}, b"")
        self.assertEqual(status, 404)


class RelayLinkTest(unittest.TestCase):
    def test_reconnect_backoff(self):
        attempts = {"n": 0}

        async def connect():
            attempts["n"] += 1
            raise ConnectionError("refused")

        delays = []

        async def sleep(delay):
            delays.append(delay)

        link = relay_mod.RelayLink(
            "wss://island.example/island/relay/ws", agent_id="agent_x",
            connect=connect, sleep=sleep, heartbeat_s=None)
        reason = asyncio.run(link.run(max_attempts=3))
        self.assertEqual(reason, "connect_failed")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(delays, [1.0, 2.0])
        self.assertEqual(link.delays, [1.0, 2.0])

    def test_socket_url_rules(self):
        self.assertEqual(
            relay_mod.relay_socket_url(
                None, island_url="https://island.example/island"),
            "wss://island.example/island/relay/ws")
        self.assertEqual(
            relay_mod.relay_socket_url(
                {"ws_url": "wss://stale.example/relay/ws"},
                island_url="https://island.example/island"),
            "wss://island.example/island/relay/ws")
        self.assertEqual(
            relay_mod.relay_socket_url(
                None, island_url="http://127.0.0.1:8001"),
            "ws://127.0.0.1:8001/relay/ws")
        with self.assertRaises(relay_mod.RelayUnavailable):
            relay_mod.relay_socket_url(
                {"ws_url": "ws://island.example/relay/ws"},
                island_url="https://island.example/island", env={})

    def test_websocket_transport_headers(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        from agent_here_sdk.install_identity import ensure_install_identity
        ident = ensure_install_identity(home, {})
        captured = {}
        fake = types.ModuleType("websockets")

        async def connect(target, additional_headers=None, **kw):
            captured["target"] = target
            captured["headers"] = additional_headers
            return object()

        fake.connect = connect
        original = sys.modules.get("websockets")
        sys.modules["websockets"] = fake
        try:
            transport = WebSocketTransport(CredentialManager(home, {}))
            factory = transport.connect(
                "wss://island.example/island/relay/ws",
                enroll_id="enr_1", enroll_token="ticket-secret")
            asyncio.run(factory())
        finally:
            if original is None:
                sys.modules.pop("websockets", None)
            else:
                sys.modules["websockets"] = original
        self.assertIn("enroll=enr_1", captured["target"])
        self.assertNotIn(ident["install_secret"], captured["target"])
        self.assertNotIn("ticket-secret", captured["target"])
        self.assertEqual(captured["headers"]["X-Install-Id"],
                         ident["install_id"])
        self.assertEqual(captured["headers"]["Authorization"],
                         f"Bearer {ident['install_secret']}")
        self.assertEqual(captured["headers"]["X-Enroll-Token"],
                         "ticket-secret")


class DirectFailureRelayAttachTest(unittest.TestCase):
    """직접 실패 -> relay 프록시 -> 수신 노드 attach dispatch로 전달."""

    def test_direct_unreachable_falls_back_to_relay_attach(self):
        sender_tmp = tempfile.TemporaryDirectory()
        receiver_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(sender_tmp.cleanup)
        self.addCleanup(receiver_tmp.cleanup)
        sender_home = Path(sender_tmp.name)
        receiver_home = Path(receiver_tmp.name)
        seed_node_cert(sender_home, "agent-a")
        receiver_state = here_node._NodeState(
            413, "127.0.0.1", receiver_home, "agent-b", "B")
        member = {"agent_id": "agent-b", "status": "online",
                  "same_network": True,
                  "node_url": "https://192.168.1.20:413",
                  "network_id": "net_x"}
        calls = []

        def island_transport(method, url, body, headers):
            path = urlsplit(url).path
            calls.append(path)
            if "/relay/" in path:
                # island가 수신 노드의 relay 소켓으로 request 프레임을
                # 중계하는 것을 흉내낸다: 같은 dispatch 경로를 탄다.
                status, _, raw = here_node.dispatch_relay_request(
                    receiver_state, "POST", "/a2a", "", {},
                    json.dumps(body).encode())
                return status, json.loads(raw.decode())
            if method == "GET" and "/group-sessions/" in path:
                import time
                return 200, {
                    "room_id": "room1", "members": [member],
                    "direct": {"expires_at": time.time() + 3600,
                               "send": {"agent-b": {"token": "ab" * 32}},
                               "recv": {}}}
            return 200, {"ok": True}

        client = make_client(island_transport, sender_home)
        doc = sender_home / "doc.txt"
        doc.write_bytes(b"wsl relay body")

        def unreachable(url, payload, headers, timeout):
            # WSL NAT 내부 주소 등: 같은 네트워크 판정이어도 닿지 않는다
            raise ConnectionError("unreachable")

        result = client.send_file("room1", "agent-b", doc,
                                  http_post=unreachable)
        self.assertEqual(result["route"], "relay")
        self.assertTrue(result["ack"]["ack"])
        self.assertEqual(result["ack"]["agent_id"], "agent-b")
        self.assertEqual(result["attempts"][0]["route"], "direct")
        self.assertFalse(result["attempts"][0]["ok"])
        records = [json.loads(line) for line in
                   here_node.inbox_path(receiver_home)
                   .read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["type"], "group_file")
        self.assertEqual(Path(records[-1]["saved_to"]).read_bytes(),
                         b"wsl relay body")


class RelayLoopReregisterTest(unittest.TestCase):
    def test_terminal_ticket_triggers_reregister(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        relay_mod.persist_register_ticket(home, {
            "ws_url": "wss://island.example/island/relay/ws",
            "enroll_id": "enr_old", "enroll_token": "old-secret",
            "mode": "register", "expires_in_s": 120})
        state = here_node._NodeState(
            413, "127.0.0.1", home, "agent-a", "A", env={},
            island_url="https://island.example/island")
        state.relay_enabled = True
        links = []

        class FakeLink:
            def __init__(self, ws_url, **kw):
                self.kw = kw
                self.attempts = 1
                self.last_error = ""
                links.append(self)

            async def run(self):
                if len(links) == 1:
                    return "error:invalid_enrollment"
                self.kw["on_registered"]({
                    "type": "registered", "ok": True,
                    "agent_id": "agent_island_a",
                    "relay_url": "https://island.example/island/relay/agent_island_a"})
                state._watcher_stop.set()
                return "registered"

        register_calls = []

        def fake_register(agent_id, name, node_url, home_, env, island_url):
            register_calls.append(agent_id)
            relay_mod.persist_register_ticket(home_, {
                "ws_url": "wss://island.example/island/relay/ws",
                "enroll_id": "enr_new", "enroll_token": "new-secret",
                "mode": "register", "expires_in_s": 120})
            return {"ok": True, "registered": False,
                    "relay_enroll_required": True}

        original_link = relay_mod.RelayLink
        original_register = here_node._register_attempt
        original_poll = here_node.RELAY_POLL_S
        relay_mod.RelayLink = FakeLink
        here_node._register_attempt = fake_register
        here_node.RELAY_POLL_S = 0.01
        try:
            asyncio.run(here_node._relay_loop_async(state))
        finally:
            relay_mod.RelayLink = original_link
            here_node._register_attempt = original_register
            here_node.RELAY_POLL_S = original_poll
        self.assertEqual(register_calls, ["agent-a"])
        self.assertEqual(len(links), 2)
        self.assertEqual(links[1].kw["enroll_id"], "enr_new")
        self.assertEqual(state.island_agent_id, "agent_island_a")
        ticket = relay_mod.load_relay_ticket(home)
        self.assertNotIn("enroll_id", ticket)
        self.assertEqual(ticket["island_agent_id"], "agent_island_a")


if __name__ == "__main__":
    unittest.main()
