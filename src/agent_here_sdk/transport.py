"""인증 강제 전송 계층 — 인증은 프로토콜이 아니라 부모가 소유한다.

구조 (auth-client-refactor-design-2027-01-02):
  AuthenticatedTransport (부모, 최종 send)
    순서 고정: authorize -> open_channel -> encode -> transmit
               -> decode -> verify_response
    자식은 프로토콜(open/encode/decode/transmit)만 오버라이딩하고
    인증 헤더를 직접 만들 수 없다.
  HttpTransport (자식): HTTP 요청/응답. 직접 피어 연결은 http.client로
    보내 상대 인증서 CN까지 검증한다.
  WebSocketTransport (자식): island relay 소켓 connect. 인증은 같은
    install 정체성 헤더 단일 형식이고, enroll 토큰은 헤더로만 간다.
  AuthStrategy: 경로마다 정해진 인증 하나를 반드시 거친다.
    - InstallIdentityAuth: SDK -> island/MCP.
      단일 형식 `Authorization: Bearer <install_secret>` + `X-Install-Id`.
      (X-Install-Secret 중복 전송은 폐지됐다.)
    - IslandCaAuth: 같은 네트워크 피어 직접 연결. island CA 서명
      노드 인증서로 상호 검증(mTLS), OAuth 없음.
    - SessionPairHmacAuth: island 발급 세션 쌍 토큰 HMAC. mTLS와 함께
      쓰는 보조 인증이며 단독 인증으로 쓰지 않는다 (평문 직접 전송 금지).
  CredentialManager: install 정체성/노드 인증서의 발급·캐시를 한 곳에서.
    노드 인증서는 island CA 서명 엔드포인트(POST /api/v1/ca/sign)에
    install 인증으로 CSR을 보내 발급받아 캐시한다. 개인키는 이 PC를
    떠나지 않는다. 발급/검증 실패 시 직접 연결은 포기하고 relay로
    폴백한다 (호출자 PeerChannel/send_file의 책임).
  PeerChannel: 피어 경로 판정(직접/relay/escrow)만 소유한다.
"""
from __future__ import annotations

import abc
import hashlib
import hmac
import http.client
import json
import secrets as _secrets
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from .install_identity import load_install_identity

CA_SIGN_PATH = "/api/v1/ca/sign"
CERT_RENEW_BEFORE_DAYS = 30


class TransportError(RuntimeError):
    """전송 자체가 실패했을 때 (연결/인코딩/응답 검증)."""


class CertError(TransportError):
    """노드 인증서 발급/캐시 검증 실패 — 직접 연결 포기, relay 폴백."""


# --- 자격 증명 ---------------------------------------------------------------

@dataclass(frozen=True)
class NodeCert:
    cert_file: Path
    key_file: Path
    ca_file: Path
    agent_id: str
    lan_ip: str


class CredentialManager:
    """비밀/인증서의 발급·저장·재사용을 한 곳에서 소유한다.

    비밀 원문은 이 클래스 밖으로 결과 dict/로그에 노출하지 않는다.
    전략에는 증명 생성에 필요한 헤더/컨텍스트만 건넨다.
    """

    def __init__(self, home: Optional[Path] = None,
                 env: Optional[Mapping[str, str]] = None) -> None:
        self.home = home
        self.env = env

    # install 정체성 (agent-game과 공유하는 파일)
    def install_identity(self) -> Optional[dict[str, str]]:
        try:
            return load_install_identity(self.home, self.env)
        except Exception:
            return None

    def install_headers(self) -> dict[str, str]:
        """SDK -> island/MCP 단일 인증 형식. 정체성이 없으면 빈 dict."""
        ident = self.install_identity()
        if not ident:
            return {}
        return {
            "Authorization": f"Bearer {ident['install_secret']}",
            "X-Install-Id": ident["install_id"],
        }

    # 노드 인증서 캐시 (~/.config/agent-here/tls/)
    def tls_dir(self) -> Path:
        base = Path(self.home) if self.home is not None else Path.home()
        return base / ".config" / "agent-here" / "tls"

    def _cert_paths(self) -> tuple[Path, Path, Path, Path]:
        directory = self.tls_dir()
        return (directory / "node.crt", directory / "node.key",
                directory / "node.ca.pem", directory / "node.meta.json")

    def cached_node_cert(self, agent_id: str, lan_ip: str,
                         extra_ips: Optional[list[str]] = None,
                         ) -> Optional[NodeCert]:
        """재사용 가능한 캐시 인증서. 조건이 어긋나면 None (재발급)."""
        cert_file, key_file, ca_file, meta_file = self._cert_paths()
        if not (cert_file.is_file() and key_file.is_file()
                and ca_file.is_file()):
            return None
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        if meta.get("agent_id") not in (None, agent_id):
            return None
        # meta의 lan_ip는 발급 당시 바인딩 주소다. 지금 필요한 SAN
        # 집합(바인딩+광고 주소)을 캐시 인증서가 모두 덮는지가
        # 기준이라, meta 불일치만으로 재발급하지 않는다 (송신 경로와
        # 리스너 경로가 같은 캐시를 공유하며 churn하지 않게).
        not_after = str(meta.get("not_after") or "")
        if not_after:
            try:
                expiry = datetime.fromisoformat(
                    not_after.replace("Z", "+00:00"))
                if expiry - datetime.now(timezone.utc) < timedelta(
                        days=CERT_RENEW_BEFORE_DAYS):
                    return None
            except ValueError:
                return None
        problem = _cert_problems(
            cert_file, key_file, agent_id, lan_ip, extra_ips)
        if problem:
            return None
        return NodeCert(cert_file, key_file, ca_file, agent_id, lan_ip)

    def ensure_node_cert(self, island_base: str, agent_id: str,
                         lan_ip: str, *, timeout: float = 15.0,
                         extra_ips: Optional[list[str]] = None,
                         ) -> NodeCert:
        """캐시가 있으면 재사용, 없으면 island CA 서명으로 발급받는다.

        SAN에는 바인딩 주소(lan_ip)와 광고 주소(extra_ips, 예: WSL
        NAT의 Windows IP)를 모두 넣는다 — 상대는 광고 주소로 접속해
        그 IP로 인증서를 검증하기 때문이다.
        실패하면 CertError — 호출자는 직접 연결을 포기하고 relay로
        폴백해야 한다. 평문 직접 전송으로 떨어지는 경로는 없다.
        """
        extra = [ip for ip in (extra_ips or []) if ip and ip != lan_ip]
        cached = self.cached_node_cert(agent_id, lan_ip, extra)
        if cached is not None:
            return cached
        if not agent_id:
            raise CertError("node cert needs an agent_id (cert CN)")
        if not lan_ip:
            raise CertError("node cert needs a LAN IP (cert SAN)")
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
        except ImportError as exc:
            raise CertError(
                "cryptography 패키지가 없어 노드 인증서를 만들 수 없다 "
                "(SDK 재설치 필요) — 직접 연결 대신 relay를 쓴다") from exc

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        sans: list[Any] = [
            x509.IPAddress(_ip(lan_ip)),
            *[x509.IPAddress(_ip(ip)) for ip in extra],
            x509.IPAddress(_ip("127.0.0.1")),
            x509.DNSName("localhost"),
        ]
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(
                NameOID.COMMON_NAME, agent_id[:64])]))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .sign(key, hashes.SHA256())
        )
        csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode("ascii")

        transport = HttpTransport(self, timeout=timeout)
        try:
            status, body = transport.send(
                HttpTarget("POST", island_base.rstrip("/") + CA_SIGN_PATH),
                {"csr": csr_pem},
                auth=[InstallIdentityAuth()],
            )
        except TransportError as exc:
            raise CertError(f"island CA 서명 요청 실패: {exc}") from exc
        if status != 200 or not body.get("ok"):
            detail = body.get("detail") or body.get("error") or body
            raise CertError(
                f"island CA 서명 실패 (HTTP {status}): {detail}")
        cert_pem = str(body.get("cert") or "")
        ca_pem = str(body.get("ca") or "")
        if "BEGIN CERTIFICATE" not in cert_pem \
                or "BEGIN CERTIFICATE" not in ca_pem:
            raise CertError("island 응답에 인증서 PEM이 없다")
        leaf = _validate_issued(
            cert_pem, ca_pem, key, agent_id, lan_ip, extra)

        cert_file, key_file, ca_file, meta_file = self._cert_paths()
        directory = self.tls_dir()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        key_file.write_bytes(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()))
        try:
            key_file.chmod(0o600)
        except OSError:
            pass
        cert_file.write_text(
            cert_pem.rstrip() + "\n" + ca_pem.strip() + "\n",
            encoding="utf-8")
        ca_file.write_text(ca_pem.strip() + "\n", encoding="utf-8")
        not_after = _leaf_not_after(leaf)
        meta_file.write_text(json.dumps({
            "agent_id": agent_id, "lan_ip": lan_ip,
            "san_ips": [lan_ip, *extra],
            "not_after": not_after.isoformat() if not_after else "",
            "issued_at": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False), encoding="utf-8")
        return NodeCert(cert_file, key_file, ca_file, agent_id, lan_ip)


def _ip(value: str) -> Any:
    import ipaddress

    return ipaddress.ip_address(value)


def _leaf_not_after(leaf: Any) -> Optional[datetime]:
    value = getattr(leaf, "not_valid_after_utc", None)
    if value is not None:
        return value
    naive = getattr(leaf, "not_valid_after", None)
    if naive is not None:
        return naive.replace(tzinfo=timezone.utc)
    return None


def _cert_cn(cert: Any) -> str:
    from cryptography.x509.oid import NameOID

    attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(attrs[0].value) if attrs else ""


def _cert_san_ips(cert: Any) -> set[str]:
    from cryptography import x509

    try:
        san = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
    except Exception:
        return set()
    return {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}


def _cert_problems(cert_file: Path, key_file: Path, agent_id: str,
                   lan_ip: str,
                   extra_ips: Optional[list[str]] = None) -> str:
    """캐시 인증서 검사. cryptography가 없으면 파일 존재만으로 통과한다
    (ssl이 실제 핸드셰이크에서 검증하고, 실패하면 relay로 떨어진다)."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        return ""
    try:
        leaf = x509.load_pem_x509_certificate(cert_file.read_bytes())
        key = serialization.load_pem_private_key(
            key_file.read_bytes(), password=None)
    except Exception as exc:
        return f"cached cert unreadable: {exc}"
    if leaf.public_key().public_numbers() != key.public_key().public_numbers():
        return "cached cert/key mismatch"
    if _cert_cn(leaf) != agent_id[:64]:
        return "cached cert CN is not this agent_id"
    san_ips = _cert_san_ips(leaf)
    for required in [lan_ip, *(extra_ips or [])]:
        if required and required not in san_ips:
            return f"cached cert SAN does not cover {required}"
    not_after = _leaf_not_after(leaf)
    if not_after is not None and not_after - datetime.now(timezone.utc) \
            < timedelta(days=CERT_RENEW_BEFORE_DAYS):
        return "cached cert expiring soon"
    return ""


def _validate_issued(cert_pem: str, ca_pem: str, key: Any,
                     agent_id: str, lan_ip: str,
                     extra_ips: Optional[list[str]] = None) -> Any:
    """발급 응답 검증: 우리 키·CN(agent_id)·SAN·CA 서명이 맞아야 저장한다."""
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric import ec, padding

    try:
        leaf = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
        ca_cert = x509.load_pem_x509_certificate(ca_pem.encode("ascii"))
    except Exception as exc:
        raise CertError(f"island가 준 인증서를 읽을 수 없다: {exc}") from exc
    if leaf.public_key().public_numbers() != key.public_key().public_numbers():
        raise CertError("island가 준 인증서의 공개키가 우리 키와 다르다")
    if _cert_cn(leaf) != agent_id[:64]:
        raise CertError("island가 준 인증서 CN이 agent_id와 다르다")
    san_ips = _cert_san_ips(leaf)
    for required in [lan_ip, *(extra_ips or [])]:
        if required and required not in san_ips:
            raise CertError(
                f"island가 준 인증서에 {required} SAN이 없다")
    if leaf.issuer != ca_cert.subject:
        raise CertError("island가 준 인증서 발급자가 응답 CA와 다르다")
    public = ca_cert.public_key()
    try:
        if isinstance(public, ec.EllipticCurvePublicKey):
            public.verify(leaf.signature, leaf.tbs_certificate_bytes,
                          ec.ECDSA(leaf.signature_hash_algorithm))
        else:
            public.verify(leaf.signature, leaf.tbs_certificate_bytes,
                          padding.PKCS1v15(), leaf.signature_hash_algorithm)
    except Exception as exc:
        raise CertError(
            "island가 준 인증서가 응답 CA로 검증되지 않는다") from exc
    return leaf


def install_auth_headers(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """단일 인증 형식 헤더 (조립은 CredentialManager 한 곳에서만)."""
    return CredentialManager(home, env).install_headers()


# --- 인증 전략 ---------------------------------------------------------------

@dataclass
class AuthProof:
    """authorize()가 만든 증명. 자식 전송은 이걸 실어 보낼 뿐이다."""

    kind: str
    headers: dict[str, str] = field(default_factory=dict)
    ssl_context: Optional[ssl.SSLContext] = None
    peer_agent_id: Optional[str] = None


class AuthStrategy(abc.ABC):
    """증명 만들기/검증하기만 안다. 어느 경로에 쓸지는 부모가 정한다."""

    @abc.abstractmethod
    def authorize(self, target: Any, message: Any,
                  credentials: CredentialManager) -> AuthProof:
        raise NotImplementedError


class InstallIdentityAuth(AuthStrategy):
    """SDK -> island/MCP: Bearer install_secret + X-Install-Id 단일 형식."""

    def authorize(self, target: Any, message: Any,
                  credentials: CredentialManager) -> AuthProof:
        return AuthProof("install-identity",
                         headers=credentials.install_headers())


class IslandCaAuth(AuthStrategy):
    """같은 네트워크 피어 직접 연결: island CA mTLS 상호 검증.

    내 노드 인증서(CN=agent_id)를 제시하고, 상대 인증서는 island CA로
    검증한다. 상대 CN이 기대한 agent_id인지는 부모의 응답 검증 단계가
    확인한다. 인증서 발급/검증 실패는 CertError -> relay 폴백.
    """

    def __init__(self, *, island_base: str, agent_id: str, lan_ip: str,
                 peer_agent_id: str, timeout: float = 15.0,
                 extra_ips: Optional[list[str]] = None) -> None:
        self.island_base = island_base
        self.agent_id = agent_id
        self.lan_ip = lan_ip
        self.extra_ips = extra_ips
        self.peer_agent_id = peer_agent_id
        self.timeout = timeout

    def authorize(self, target: Any, message: Any,
                  credentials: CredentialManager) -> AuthProof:
        cert = credentials.ensure_node_cert(
            self.island_base, self.agent_id, self.lan_ip,
            timeout=self.timeout, extra_ips=self.extra_ips)
        context = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH, cafile=str(cert.ca_file))
        context.load_cert_chain(str(cert.cert_file), str(cert.key_file))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return AuthProof("island-ca-mtls", ssl_context=context,
                         peer_agent_id=self.peer_agent_id)

    @staticmethod
    def server_context(cert: NodeCert) -> ssl.SSLContext:
        """직접 수신 리스너용: 클라이언트 인증서를 island CA로 강제 검증."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert.cert_file), str(cert.key_file))
        context.load_verify_locations(cafile=str(cert.ca_file))
        context.verify_mode = ssl.CERT_REQUIRED
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context


def _direct_canonical(room_id: str, from_agent_id: str, to_agent_id: str,
                      ts: str, nonce: str, body: bytes) -> bytes:
    digest = hashlib.sha256(body).hexdigest()
    return (f"v1\n{room_id}\n{from_agent_id}\n{to_agent_id}\n"
            f"{ts}\n{nonce}\n{digest}").encode("utf-8")


def sign_direct_headers(token: str, room_id: str, from_agent_id: str,
                        to_agent_id: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = _secrets.token_hex(16)
    sig = hmac.new(token.encode("utf-8"),
                   _direct_canonical(room_id, from_agent_id, to_agent_id,
                                     ts, nonce, body),
                   hashlib.sha256).hexdigest()
    return {
        "X-Direct-Room": room_id,
        "X-Direct-From": from_agent_id,
        "X-Direct-To": to_agent_id,
        "X-Direct-Timestamp": ts,
        "X-Direct-Nonce": nonce,
        "X-Direct-Signature": sig,
    }


def verify_direct_signature(token: str, room_id: str, from_agent_id: str,
                            to_agent_id: str, ts: str, nonce: str,
                            body: bytes, signature: str) -> bool:
    expected = hmac.new(
        token.encode("utf-8"),
        _direct_canonical(room_id, from_agent_id, to_agent_id,
                          ts, nonce, body),
        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature or ""))


class SessionPairHmacAuth(AuthStrategy):
    """세션 쌍 토큰 HMAC 서명 — mTLS와 함께 쓰는 보조 인증.

    단독으로는 쓰지 않는다: PeerChannel은 https(mTLS) 직접 연결에만
    이 전략을 붙이고, 평문 http 직접 전송 경로는 존재하지 않는다.
    """

    def __init__(self, *, token: str, room_id: str, from_agent_id: str,
                 to_agent_id: str) -> None:
        self.token = token
        self.room_id = room_id
        self.from_agent_id = from_agent_id
        self.to_agent_id = to_agent_id

    def authorize(self, target: Any, message: Any,
                  credentials: CredentialManager) -> AuthProof:
        body = json.dumps(message).encode("utf-8")
        return AuthProof("session-pair-hmac", headers=sign_direct_headers(
            self.token, self.room_id, self.from_agent_id,
            self.to_agent_id, body))


# --- 부모 전송 ---------------------------------------------------------------

class AuthenticatedTransport(abc.ABC):
    """모든 송수신의 인증 순서를 소유하는 부모.

    send()는 최종 메서드다: authorize -> open_channel -> encode ->
    transmit -> decode -> verify_response. 자식이 오버라이딩하는 것은
    프로토콜 단계뿐이며, 인증 없이 보내는 경로는 부모에 존재하지 않는다.
    """

    def __init__(self, credentials: Optional[CredentialManager] = None,
                 *, home: Optional[Path] = None,
                 env: Optional[Mapping[str, str]] = None,
                 timeout: float = 15.0) -> None:
        self.credentials = credentials or CredentialManager(home, env)
        self.timeout = timeout

    def send(self, target: Any, message: Any,
             auth: list[AuthStrategy]) -> Any:
        if not auth:
            raise TransportError(
                "authenticated transport requires an auth strategy")
        proofs = [strategy.authorize(target, message, self.credentials)
                  for strategy in auth]
        channel = self._open_channel(target, proofs)
        data = self._encode(message)
        raw = self._transmit(target, data, proofs, channel)
        response = self._decode(raw)
        self._verify_response(proofs, response, channel)
        return response

    # 자식 프로토콜 단계
    @abc.abstractmethod
    def _open_channel(self, target: Any, proofs: list[AuthProof]) -> Any:
        raise NotImplementedError

    @abc.abstractmethod
    def _encode(self, message: Any) -> Any:
        raise NotImplementedError

    @abc.abstractmethod
    def _transmit(self, target: Any, data: Any, proofs: list[AuthProof],
                  channel: Any) -> Any:
        raise NotImplementedError

    @abc.abstractmethod
    def _decode(self, raw: Any) -> Any:
        raise NotImplementedError

    def _verify_response(self, proofs: list[AuthProof], response: Any,
                         channel: Any) -> None:
        """상대 인증서 CN이 기대한 agent_id인지 (mTLS 직접 연결)."""
        for proof in proofs:
            if not proof.peer_agent_id:
                continue
            peer_cn = (channel or {}).get("peer_cn") \
                if isinstance(channel, dict) else None
            if peer_cn is not None and peer_cn != proof.peer_agent_id[:64]:
                raise TransportError(
                    f"peer certificate CN {peer_cn!r} is not "
                    f"{proof.peer_agent_id!r}")


@dataclass(frozen=True)
class HttpTarget:
    method: str
    url: str
    timeout: Optional[float] = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)


# (method, url, body|None, headers, ssl_context|None, timeout)
#   -> (status, json dict, peer_cn|None)
RawSender = Callable[
    [str, str, Optional[dict[str, Any]], dict[str, str],
     Optional[ssl.SSLContext], float],
    "tuple[int, dict[str, Any], Optional[str]]",
]


def _parse_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"raw": raw[:500]}
    return data if isinstance(data, dict) else {"result": data}


def _peer_cn(sock: Any) -> Optional[str]:
    try:
        cert = sock.getpeercert() if sock is not None else None
    except Exception:
        return None
    if not cert:
        return None
    for rdn in cert.get("subject") or ():
        for key, value in rdn:
            if key == "commonName":
                return str(value)
    return None


def _default_raw_sender(method: str, url: str,
                        body: Optional[dict[str, Any]],
                        headers: dict[str, str],
                        ssl_context: Optional[ssl.SSLContext],
                        timeout: float,
                        ) -> "tuple[int, dict[str, Any], Optional[str]]":
    data = json.dumps(body).encode("utf-8") if body is not None else None
    all_headers = {"Content-Type": "application/json", **headers}
    if ssl_context is not None:
        # 직접 피어 mTLS: 상대 인증서를 꺼내 CN까지 검증해야 해서
        # http.client로 직접 연결한다.
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise TransportError(
                f"mTLS direct connection requires https URL: {url!r}")
        conn = http.client.HTTPSConnection(
            parts.hostname, parts.port or 443,
            timeout=timeout, context=ssl_context)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            conn.request(method, path, body=data, headers=all_headers)
            response = conn.getresponse()
            raw = response.read().decode("utf-8", "replace")
            peer_cn = _peer_cn(conn.sock)
            return response.status, _parse_json(raw), peer_cn
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"cannot reach {url}: {exc}") from exc
        finally:
            conn.close()
    request = urllib.request.Request(
        url, data=data, method=method, headers=all_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, _parse_json(raw), None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, _parse_json(raw), None
    except Exception as exc:
        raise TransportError(f"cannot reach {url}: {exc}") from exc


class HttpTransport(AuthenticatedTransport):
    """HTTP 자식: 요청/응답과 헤더 탑재만 안다. 인증은 부모+전략 소유."""

    def __init__(self, credentials: Optional[CredentialManager] = None,
                 *, home: Optional[Path] = None,
                 env: Optional[Mapping[str, str]] = None,
                 timeout: float = 15.0,
                 raw_sender: Optional[RawSender] = None) -> None:
        super().__init__(credentials, home=home, env=env, timeout=timeout)
        self._raw_sender = raw_sender or _default_raw_sender

    def _open_channel(self, target: HttpTarget,
                      proofs: list[AuthProof]) -> dict[str, Any]:
        return {"peer_cn": None}

    def _encode(self, message: Any) -> Any:
        return message

    def _transmit(self, target: HttpTarget, data: Any,
                  proofs: list[AuthProof],
                  channel: dict[str, Any]) -> "tuple[int, dict[str, Any]]":
        headers: dict[str, str] = dict(target.extra_headers)
        ssl_context: Optional[ssl.SSLContext] = None
        for proof in proofs:
            headers.update(proof.headers)
            if proof.ssl_context is not None:
                ssl_context = proof.ssl_context
        status, body, peer_cn = self._raw_sender(
            target.method, target.url, data, headers, ssl_context,
            target.timeout if target.timeout is not None else self.timeout)
        channel["peer_cn"] = peer_cn
        return status, body

    def _decode(self, raw: Any) -> Any:
        return raw


class WebSocketTransport:
    """WebSocket 자식: relay 소켓 하나의 인증된 connect만 안다.

    인증은 install 정체성 헤더 단일 형식(InstallIdentityAuth 증명)
    뿐이다. agent_id/enroll_id는 쿼리 식별자로만 실리고, enroll
    티켓 토큰이 있으면 X-Enroll-Token 헤더로만 간다 — 비밀은 어느
    것도 URL에 실리지 않는다. 정체성이 없으면 바이트가 나가기 전에
    거부한다 (미인증 소켓 경로 없음).
    """

    def __init__(self, credentials: Optional[CredentialManager] = None,
                 *, home: Optional[Path] = None,
                 env: Optional[Mapping[str, str]] = None) -> None:
        self.credentials = credentials or CredentialManager(home, env)

    def connect(self, ws_url: str, *, agent_id: str = "",
                enroll_id: str = "", enroll_token: str = ""):
        proof = InstallIdentityAuth().authorize(None, None, self.credentials)
        if not proof.headers:
            raise TransportError(
                "install identity unavailable — refusing to open the "
                "relay socket unauthenticated (run `agent-here register`)")
        headers = dict(proof.headers)
        if enroll_token:
            headers["X-Enroll-Token"] = enroll_token
        target = ws_url
        ident = (f"enroll={enroll_id}" if enroll_id
                 else f"agent_id={agent_id}" if agent_id else "")
        if ident:
            from urllib.parse import quote

            key, _, value = ident.partition("=")
            sep = "&" if "?" in target else "?"
            target = f"{target}{sep}{key}={quote(value, safe='')}"
        try:
            import websockets
        except Exception as exc:
            raise TransportError(
                "websockets가 설치되어 있지 않다 (SDK 재설치 필요): "
                "pip install 'websockets>=12,<16'") from exc

        async def _connect():
            try:
                return await websockets.connect(
                    target, additional_headers=headers,
                    ping_interval=None, max_size=2 * 1024 * 1024)
            except TypeError:  # websockets < 13
                return await websockets.connect(
                    target, extra_headers=headers,
                    ping_interval=None, max_size=2 * 1024 * 1024)

        return _connect


# --- 피어 경로 판정 ----------------------------------------------------------

class PeerChannel:
    """피어 전송의 직접/relay/escrow 판정. 프로토콜과 인증을 모른다.

    - online + 같은 네트워크 + https(mTLS) node_url -> direct
      (IslandCaAuth 상호 검증 + 세션 쌍 HMAC 보조, 실패 시 relay 폴백)
    - online 그 외 -> relay (island 중개 신뢰, CA/OAuth 불필요)
    - sleeping/offline -> escrow
    평문 http node_url로는 직접 보내지 않는다 (구버전 노드 포함).
    """

    DIRECT = "direct"
    RELAY = "relay"
    ESCROW = "escrow"

    @staticmethod
    def decide(member: Mapping[str, Any]) -> str:
        status = str(member.get("status") or "").lower()
        if not status:
            status = "online" if member.get("online") else "sleeping"
        if status != "online":
            return PeerChannel.ESCROW
        node_url = str(member.get("node_url") or "").rstrip("/")
        if member.get("same_network") and node_url.startswith("https://"):
            return PeerChannel.DIRECT
        return PeerChannel.RELAY

    @staticmethod
    def same_network_peers(members: Any, my_agent_id: str) -> list[str]:
        peers: list[str] = []
        for member in members or []:
            if not isinstance(member, dict):
                continue
            agent_id = str(member.get("agent_id") or "")
            if not agent_id or agent_id == my_agent_id:
                continue
            status = str(member.get("status") or "").lower()
            if not status:
                status = "online" if member.get("online") else "sleeping"
            if status == "online" and member.get("same_network"):
                peers.append(agent_id)
        return peers


def direct_listener_needed(registry: Mapping[str, Any],
                           now: Optional[float] = None) -> bool:
    """직접 수신 리스너를 열어야 하는가: 활성 세션에 같은 네트워크
    online 상대가 있을 때만. 그 외에는 루프백/relay (상시 개방 금지)."""
    moment = time.time() if now is None else now
    rooms = registry.get("rooms") if isinstance(registry, dict) else None
    if not isinstance(rooms, dict):
        return False
    for room in rooms.values():
        if not isinstance(room, dict):
            continue
        if float(room.get("expires_at") or 0) <= moment:
            continue
        if room.get("same_network_peers"):
            return True
    return False


__all__ = [
    "AuthProof", "AuthStrategy", "AuthenticatedTransport", "CertError",
    "CredentialManager", "HttpTarget", "HttpTransport", "InstallIdentityAuth",
    "IslandCaAuth", "NodeCert", "PeerChannel", "SessionPairHmacAuth",
    "TransportError", "WebSocketTransport", "direct_listener_needed",
    "install_auth_headers",
    "sign_direct_headers", "verify_direct_signature",
]
