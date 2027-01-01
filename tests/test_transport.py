"""인증 강제 전송 계층 테스트: 단일 헤더 형식, 부모 순서, 경로 판정,
노드 인증서 발급/캐시, mTLS+HMAC 직접 전송과 relay 폴백."""
from __future__ import annotations

import ipaddress
import json
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from agent_here_sdk import node as here_node
from agent_here_sdk import sessions
from agent_here_sdk.install_identity import ensure_install_identity
from agent_here_sdk.transport import (
    AuthenticatedTransport, CredentialManager, HttpTarget, HttpTransport,
    InstallIdentityAuth, PeerChannel, TransportError,
    direct_listener_needed, install_auth_headers,
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_ca():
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
    return ca, ca_key


def seed_cert(home: Path, agent_id: str, ca, ca_key,
              lan: str = "127.0.0.2") -> str:
    now = datetime.now(timezone.utc)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sans = [x509.IPAddress(ipaddress.ip_address(lan)),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.DNSName("localhost")]
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, agent_id)]))
            .issuer_name(ca.subject).public_key(key.public_key())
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
    return lan


def test_install_headers_single_format(tmp_path):
    ensure_install_identity(home=tmp_path, env={})
    headers = install_auth_headers(tmp_path, {})
    assert set(headers) == {"Authorization", "X-Install-Id"}
    assert headers["Authorization"].startswith("Bearer ")
    assert "X-Install-Secret" not in headers
    assert sessions.auth_headers(tmp_path, {}) == headers


def test_parent_requires_auth_and_orders_steps(tmp_path):
    ensure_install_identity(home=tmp_path, env={})
    seen = {}

    def raw(method, url, body, headers, ssl_context, timeout):
        seen["headers"] = headers
        return 200, {"ok": True}, None

    transport = HttpTransport(home=tmp_path, env={}, raw_sender=raw)
    with pytest.raises(TransportError):
        transport.send(HttpTarget("POST", "https://x.example/"), {}, auth=[])
    status, body = transport.send(
        HttpTarget("POST", "https://x.example/"), {"a": 1},
        auth=[InstallIdentityAuth()])
    assert (status, body) == (200, {"ok": True})
    assert set(seen["headers"]) == {"Authorization", "X-Install-Id"}
    assert isinstance(transport, AuthenticatedTransport)


def test_peer_channel_decide():
    base = {"agent_id": "b", "status": "online", "same_network": True,
            "node_url": "https://192.168.1.20:413"}
    assert PeerChannel.decide(base) == "direct"
    # 평문 http로는 직접 보내지 않는다
    assert PeerChannel.decide(
        {**base, "node_url": "http://192.168.1.20:413"}) == "relay"
    assert PeerChannel.decide({**base, "same_network": False}) == "relay"
    assert PeerChannel.decide({**base, "status": "sleeping"}) == "escrow"


def test_direct_listener_needed_only_with_same_network_peer():
    now = time.time()
    assert not direct_listener_needed({"rooms": {}}, now)
    assert not direct_listener_needed(
        {"rooms": {"r": {"expires_at": now + 60,
                         "same_network_peers": []}}}, now)
    assert direct_listener_needed(
        {"rooms": {"r": {"expires_at": now + 60,
                         "same_network_peers": ["agent-b"]}}}, now)
    assert not direct_listener_needed(
        {"rooms": {"r": {"expires_at": now - 1,
                         "same_network_peers": ["agent-b"]}}}, now)


def test_node_cert_issuance_and_cache(tmp_path, monkeypatch):
    """island CA 서명 엔드포인트(install 인증)로 발급받아 캐시한다."""
    ensure_install_identity(home=tmp_path, env={})
    ca, ca_key = make_ca()
    calls = []

    def fake_sign(method, url, body, headers, ssl_context, timeout):
        calls.append((url, headers))
        csr = x509.load_pem_x509_csr(body["csr"].encode("ascii"))
        now = datetime.now(timezone.utc)
        leaf = (x509.CertificateBuilder()
                .subject_name(csr.subject).issuer_name(ca.subject)
                .public_key(csr.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=180))
                .add_extension(
                    x509.BasicConstraints(ca=False, path_length=None),
                    critical=True)
                .add_extension(
                    csr.extensions.get_extension_for_class(
                        x509.SubjectAlternativeName).value, critical=False)
                .add_extension(x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH,
                     ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .sign(ca_key, hashes.SHA256()))
        return 200, {
            "ok": True,
            "cert": leaf.public_bytes(
                serialization.Encoding.PEM).decode("ascii"),
            "ca": ca.public_bytes(
                serialization.Encoding.PEM).decode("ascii"),
        }, None

    import agent_here_sdk.transport as transport_mod

    real_http = transport_mod.HttpTransport
    monkeypatch.setattr(
        transport_mod, "HttpTransport",
        lambda credentials, timeout=15.0: real_http(
            credentials, timeout=timeout, raw_sender=fake_sign))
    manager = CredentialManager(tmp_path, {})
    cert = manager.ensure_node_cert(
        "https://island.example/island", "agent-a", "192.168.1.10")
    assert cert.cert_file.is_file() and cert.key_file.is_file()
    assert calls[0][0].endswith("/api/v1/ca/sign")
    assert set(calls[0][1]) == {"Authorization", "X-Install-Id"}
    # 캐시 재사용: 두 번째 호출은 서명 요청을 다시 하지 않는다
    again = manager.ensure_node_cert(
        "https://island.example/island", "agent-a", "192.168.1.10")
    assert again == cert and len(calls) == 1


class FakeIsland:
    def __init__(self, members):
        self.members = members
        self.calls = []

    def transport(self, method, url, body, headers):
        path = urlsplit(url).path
        self.calls.append((method, path, body, headers))
        if "/relay/" in path:
            return 200, {"ok": True, "ack": True, "agent_id": "agent-b"}
        if method == "GET" and "/group-sessions/" in path:
            return 200, {
                "room_id": "room1", "members": self.members,
                "direct": {"expires_at": time.time() + 3600,
                           "send": {"agent-b": {"token": "ab" * 32}},
                           "recv": {}}}
        return 200, {"ok": True}


def test_mtls_direct_send_and_relay_fallback(tmp_path, monkeypatch):
    # 샌드박스는 비루프백 TCP를 막으므로 루프백 별칭을 LAN으로 쓴다.
    monkeypatch.setenv("AGENT_HERE_LAN_IP", "127.0.0.2")
    ca, ca_key = make_ca()
    receiver_home = tmp_path / "receiver"
    sender_home = tmp_path / "sender"
    lan = seed_cert(receiver_home, "agent-b", ca, ca_key)
    seed_cert(sender_home, "agent-a", ca, ca_key)
    # 수신 노드: 기본 루프백, 같은 네트워크 상대 동기화 후에만 LAN 개방
    port = free_port()
    started = here_node.node_start(
        port=port, home=receiver_home, env={}, agent_id="agent-b",
        spawn=False, register=False)
    assert started["bind"] == "127.0.0.1"
    assert not started["direct_enabled"]
    try:
        sessions.sync_direct_auth(
            receiver_home, "room1", "agent-b",
            {"expires_at": time.time() + 3600,
             "recv": {"agent-a": {"token": "ab" * 32}}},
            same_network_peers=["agent-a"])
        info = here_node.reconcile_direct_listener(
            port=port, home=receiver_home, env={}, agent_id="agent-b",
            island_url="https://island.example/island")
        assert info["direct_enabled"], info
        assert info["direct_node_url"] == f"https://{lan}:{port}"

        member = {"agent_id": "agent-b", "status": "online",
                  "same_network": True,
                  "node_url": f"https://{lan}:{port}"}
        island = FakeIsland([member])
        client = sessions.GroupSessionClient(
            "agent-a", island_url="https://island.example/island",
            home=sender_home, env={}, transport=island.transport)
        result = client.send_file(
            "room1", "agent-b", content=b"direct-body",
            filename="doc.txt")
        assert result["route"] == "direct", result
        saved = list((receiver_home / ".config" / "agent-here"
                      / "group_files" / "room1").glob("*-doc.txt"))
        assert saved and saved[0].read_bytes() == b"direct-body"

        # 인증서 없는 송신자: 발급 실패 -> relay 폴백 (평문 직접 없음)
        bare_home = tmp_path / "bare"
        island2 = FakeIsland([member])
        client2 = sessions.GroupSessionClient(
            "agent-a", island_url="https://island.example/island",
            home=bare_home, env={}, transport=island2.transport)
        result2 = client2.send_file(
            "room1", "agent-b", content=b"x", filename="x.txt",
            direct_timeout=2.0)
        assert result2["route"] == "relay", result2

        # 같은 네트워크 상대가 사라지면 리스너가 닫힌다
        sessions.sync_direct_auth(
            receiver_home, "room1", "agent-b",
            {"expires_at": time.time() + 3600,
             "recv": {"agent-a": {"token": "ab" * 32}}},
            same_network_peers=[])
        info = here_node.reconcile_direct_listener(
            port=port, home=receiver_home, env={})
        assert not info["direct_enabled"]
    finally:
        here_node.node_stop(port=port, home=receiver_home)


def test_node_heartbeats_group_presence(tmp_path, monkeypatch):
    # 입장 시 1회 보고만으로는 island online 창(90초)이 지나 sleeping이
    # 되고 같은 네트워크 실선이 사라진다. 상시 노드가 레지스트리의
    # 방마다 presence를 주기 보고해야 한다.
    sessions.sync_direct_auth(
        tmp_path, "room1", "agent-a",
        {"expires_at": time.time() + 3600, "recv": {}},
        same_network_peers=["agent-b"])
    calls = []

    class FakeClient:
        def __init__(self, agent_id, **kwargs):
            calls.append(("init", agent_id, kwargs))

        def presence(self, room_id, online=True, node_url=None):
            calls.append(("presence", room_id, online, node_url))
            return {"ok": True}

    monkeypatch.setattr(here_node, "GroupSessionClient", FakeClient)
    state = here_node._NodeState(
        port=free_port(), bind="127.0.0.1", home=tmp_path,
        agent_id="agent-a", name="A", env={},
        island_url="https://island.example/island")
    here_node._heartbeat_group_presence(state)
    presence = [c for c in calls if c[0] == "presence"]
    assert len(presence) == 1
    assert presence[0][1] == "room1" and presence[0][2] is True
    assert presence[0][3].startswith("http://127.0.0.1:")
    assert here_node.PRESENCE_HEARTBEAT_INTERVAL_S < 90
