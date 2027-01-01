"""단체 세션(group session) 클라이언트 — island group-sessions API + 직접 A2A 파일 전송.

뷰어 링크 하나로 한 장소에 모이는 단체방을 SDK 명령으로 다룬다:
방 찾기/생성/조인, 입장(enter)/뷰어 나가기(viewer-exit)/탈퇴(leave),
메시지/히스토리, 깨우기(wake), 파일 전송, 오프라인 에스크로.

직접 연결은 자동이지만 상시 개방은 아니다: 노드는 기본 루프백으로
뜨고, 같은 네트워크 online 상대가 있는 활성 세션이 있을 때만 LAN
mTLS 리스너를 자동으로 연다(사용자가 NODE_BIND를 켤 필요 없음).
직접 전송은 island CA 노드 인증서 상호 검증(mTLS) + island 발급
쌍(pair) 토큰 HMAC 서명을 함께 거치며, 인증/연결 실패 시 relay로
폴백한다. 다른 네트워크는 relay, 오프라인은 escrow다.

파일 전송 경로 판정 (send_file):
  1. 상대 online + 같은 네트워크(same_network, 서버 판정) + https node_url
     -> 상대 노드 {node_url}/a2a 로 mTLS 직접 POST (실선 연결).
        평문 http node_url로는 직접 보내지 않는다 (relay로 떨어진다).
  2. 직접 실패 또는 다른 네트워크
     -> island 경유 relay 프록시 POST {island}/relay/{island_agent_id}/a2a
        (수신 노드는 relay WebSocket에 상시 attach해 request 프레임을
        로컬 /a2a 핸들러로 dispatch한다 — relay.py)
  3. 상대 sleeping/offline, 또는 relay까지 실패
     -> 서버 에스크로 업로드 + 오프라인 안내 문구 (fallback 명시)

island 베이스는 run 모드에서 here_url origin + "/island" (endpoints.py의
here_url에서 파생), dev 모드(RUN_MODE/config run_mode)에서는 개발용
island http://<dev_host>:8001 직접이다(dev_host 비어 있으면
127.0.0.1). --island-url /
AGENT_HERE_ISLAND_URL 명시 지정이 그보다 우선한다.
인증은 transport.AuthenticatedTransport가 강제한다: island/MCP행은
공유 install identity 단일 형식(Bearer install_secret + X-Install-Id),
피어 직접행은 island CA mTLS + 쌍 토큰 HMAC. 비밀은 헤더로만 나가고
결과 dict/로그에 남지 않는다.

표준 라이브러리만 쓴다. transport/http_post를 주입하면 네트워크 없이
테스트할 수 있다.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, urlencode, urlsplit

from .endpoints import load_endpoints, resolve_run_mode
from .transport import (
    CredentialManager, HttpTarget, HttpTransport, InstallIdentityAuth,
    IslandCaAuth, PeerChannel, SessionPairHmacAuth, TransportError,
    install_auth_headers,
)
# HMAC 서명/검증 정본은 transport.SessionPairHmacAuth 쪽이다.
# 기존 이름은 호환용 재노출.
from .transport import sign_direct_headers, verify_direct_signature  # noqa: F401

# (method, url, body|None, headers) -> (status, json dict)
Transport = Callable[
    [str, str, Optional[dict[str, Any]], dict[str, str]],
    "tuple[int, dict[str, Any]]",
]
# (url, payload, headers, timeout) -> (status, json dict)
HttpPost = Callable[
    [str, dict[str, Any], dict[str, str], float],
    "tuple[int, dict[str, Any]]",
]

CAPABILITIES = ["group-session", "a2a", "relay-fallback", "relay-attach",
                "direct-auth-mtls", "direct-auth-hmac"]


class SessionError(RuntimeError):
    """단체 세션 API 호출이 실패했을 때."""

    def __init__(self, message: str, *, status: int = 0,
                 body: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body or {}


def island_base_url(
    here_url: Optional[str] = None,
    island_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """island API 베이스.

    명시 지정(--island-url) > AGENT_HERE_ISLAND_URL > dev 모드 개발용
    island 직접 주소 > here_url origin + /island. here_url을 안 주면
    endpoints 로더가 config run_mode까지 반영해 결정한다.
    """
    explicit = (island_url or "").strip()
    if not explicit and env is not None:
        explicit = (env.get("AGENT_HERE_ISLAND_URL") or "").strip()
    if not explicit and env is None:
        explicit = (os.environ.get("AGENT_HERE_ISLAND_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    url = (here_url or "").strip()
    if not url:
        return load_endpoints(env=env).island_base_url()
    # here_url만 넘어온 경우: RUN_MODE=dev면 배포 주소 파생이 아니라
    # 개발용 island를 강제한다 (잘못된 RUN_MODE는 여기서도 실패).
    # dev_host는 config.yaml에서 읽어야 하므로 endpoints 로더를 거친다
    # (루프백 상수를 직접 쓰면 다른 PC의 서버를 가리키지 못한다).
    if resolve_run_mode(env=env) == "dev":
        return load_endpoints(env=env).island_base_url()
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise SessionError(f"cannot derive island base from here_url: {url!r}")
    return f"{parts.scheme}://{parts.netloc}/island"


def auth_headers(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """공유 install identity 소유권 증명 헤더. 없으면 빈 dict.

    단일 형식 Bearer install_secret + X-Install-Id만 쓴다
    (X-Install-Secret 중복 전송 폐지). 조립은
    transport.CredentialManager 한 곳에서만 한다.
    """
    return install_auth_headers(home, env)


def load_persisted_agent(home: Optional[Path] = None) -> dict[str, Any]:
    """~/.config/agent-here/agent.json (register가 저장한 정체성).

    register.py가 작업본에 없어 파일 형식은 SKILL.md 기준(agent_id/name
    저장)으로 방어적으로 읽는다. CLI 경로는 register 흐름의
    load_persisted_identity를 우선 쓰고, 이건 라이브러리 직접 사용용
    fallback이다.
    """
    base = Path(home) if home is not None else Path.home()
    path = base / ".config" / "agent-here" / "agent.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def resolve_agent_id(
    explicit: Optional[str] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    environ: Mapping[str, str] = env if env is not None else os.environ
    from_env = (environ.get("AGENT_HERE_AGENT_ID") or "").strip()
    if from_env:
        return from_env
    persisted = load_persisted_agent(home)
    agent_id = str(persisted.get("agent_id") or "").strip()
    return agent_id or None


# --- network_id: 개인정보 없는 로컬 서브넷 해시 ---------------------------

def lan_ip() -> Optional[str]:
    """기본 경로로 나가는 인터페이스의 IPv4 주소 (패킷은 보내지 않는다).

    AGENT_HERE_LAN_IP로 명시할 수 있지만 필수는 아니다 — 기본
    경로는 OS 자동 감지(hostnet)다. 오버라이드는 escape hatch다.
    """
    override = (os.environ.get("AGENT_HERE_LAN_IP") or "").strip()
    if override:
        return override
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except Exception:
        ip = ""
    finally:
        sock.close()
    if ip and not ip.startswith("127."):
        return ip
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        return None
    return ip if ip and not ip.startswith("127.") else None


def network_id_for_ip(ip: str) -> str:
    """IP의 서브넷(/24, IPv6는 /64)을 해시한 network_id.

    원본 IP/서브넷은 드러나지 않는다. 같은 LAN의 /24 안에서는 같은 값이
    나오고, 서버가 이 값(과 접속 IP)으로 same_network를 판정한다.
    /16 등으로 넓게 잡힌 망에서는 같은 망이어도 값이 갈릴 수 있다 —
    그 경우 직접 전송 대신 relay로 떨어지는 안전한 쪽으로 동작한다.
    """
    addr = ipaddress.ip_address(ip)
    prefix = 24 if addr.version == 4 else 64
    network = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    digest = hashlib.sha256(
        f"agent-here-network:{network}".encode("utf-8")).hexdigest()
    return f"net_{digest[:16]}"


def advertised_ip(env: Optional[Mapping[str, str]] = None,
                  discover: bool = True) -> Optional[str]:
    """상대에게 공개할 내 LAN 주소 (OS 자동 감지, 수동 설정 불필요).

    네이티브/Mac/Windows는 자기 LAN IP, WSL mirrored는 그 주소
    그대로, WSL NAT는 Windows 호스트 LAN IP다. WSL NAT에서 Windows
    IP를 못 구하면 None (WSL 내부 주소를 광고하지 않는다).
    """
    from .hostnet import cached_windows_ip, detect_host_network

    if discover:
        return detect_host_network(lan_ip(), env=env).advertised_ip
    return detect_host_network(
        lan_ip(), env=env, windows_ip=cached_windows_ip()).advertised_ip


def network_id(ip: Optional[str] = None,
               discover: bool = True) -> Optional[str]:
    """내 network_id. 광고 주소 서브넷 기준이다.

    WSL NAT에서는 WSL 내부 서브넷이 아니라 Windows LAN 서브넷으로
    계산해야 같은 LAN 상대와 값이 맞는다. 주소를 못 찾으면 None
    (전부 같은 망으로 오판 방지).
    """
    addr = ip or advertised_ip(discover=discover)
    if not addr:
        return None
    try:
        return network_id_for_ip(addr)
    except ValueError:
        return None


def local_node_url(port: int, bind: Optional[str] = None) -> str:
    """presence에 보고할 내 노드 주소.

    기본은 루프백 평문 주소다 (로컬 전용). LAN 바인딩이 명시됐거나
    직접 리스너가 열린 경우에만 https LAN 주소를 보고한다 — 직접
    수신은 island CA mTLS + 쌍 토큰 HMAC를 통과한 요청만 받는다.
    """
    host = (bind or "127.0.0.1").strip()
    if host in ("127.0.0.1", "localhost", "::1"):
        return f"http://127.0.0.1:{port}"
    if host in ("0.0.0.0", "::", ""):
        host = lan_ip() or "127.0.0.1"
        if host == "127.0.0.1":
            return f"http://127.0.0.1:{port}"
    return f"https://{host}:{port}"


# --- HTTP 전송 -------------------------------------------------------------

def reportable_node_url(url: Any) -> Optional[str]:
    """presence에 보고해도 되는 node_url인가: https 직접 주소만.

    루프백 http 주소(http://127.0.0.1:<port>)를 보고하면 상대의
    직접 전송 판정(https 필수)이 그 값에 걸리고, heartbeat가 https
    주소를 다시 보고하기 전/실패 시 loopback이 남는다. https라도
    루프백 호스트면 상대 기계의 자기 자신을 가리키므로 보고하지
    않는다. 보고할 주소가 없으면 상대는 relay로 온다.
    """
    text = str(url or "").strip().rstrip("/")
    if not text:
        return None
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return None
    if host in ("localhost", "::1") or host.startswith("127."):
        return None
    return text


def _sanitize_register_response(data: dict[str, Any]) -> dict[str, Any]:
    """등록 응답에서 비밀(secret/token)을 걷어낸 요약만 남긴다."""
    relay = data.get("relay") if isinstance(data.get("relay"), dict) else {}
    return {
        "agent_id": data.get("agent_id") or data.get("id"),
        "relay_available": bool(
            relay.get("ws_url") or data.get("ws_url")
            or data.get("relay_url")),
    }


# --- 직접 A2A 인증 레지스트리: 쌍 토큰(HMAC 보조) + 같은 네트워크 상대 ---
#
# island는 install 소유권이 검증된 멤버에게만 방 상태 응답에 쌍 토큰을
# 실어준다 (send[상대]=내가 서명할 키, recv[상대]=상대 서명을 검증할
# 키). 토큰은 시간 단위로 회전하고, 수신 토큰은 세션 활성 중에만
# 로컬 레지스트리에 남는다 (leave/오프라인 보고 시 제거, 만료 시 폐기).
# 토큰 자체는 결과 dict/로그에 남기지 않는다.
# same_network_peers는 노드 프로세스가 LAN mTLS 리스너를 열지 말지를
# 판정하는 근거다: 같은 네트워크 online 상대가 있을 때만 연다.

def direct_auth_path(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "agent-here" / "direct_auth.json"


def _load_direct_registry(home: Optional[Path]) -> dict[str, Any]:
    try:
        data = json.loads(direct_auth_path(home).read_text(encoding="utf-8"))
    except Exception:
        return {"rooms": {}}
    if not isinstance(data, dict) or not isinstance(data.get("rooms"), dict):
        return {"rooms": {}}
    return data


def _save_direct_registry(home: Optional[Path],
                          registry: dict[str, Any]) -> None:
    path = direct_auth_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(registry, ensure_ascii=False),
                       encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        tmp.replace(path)
    except Exception:
        pass  # 레지스트리 실패는 직접 수신만 막고 세션은 계속된다


def sync_direct_auth(home: Optional[Path], room_id: str, agent_id: str,
                     direct: Any,
                     same_network_peers: Optional[list[str]] = None) -> None:
    """방 상태의 direct.recv + 같은 네트워크 상대를 레지스트리에 동기화한다.

    direct가 없으면(구버전 island 등) 기존 수신 토큰은 보존하고
    same_network_peers만 갱신한다. 만료 시각이 없으면 짧게 잡아
    리스너가 상시 개방으로 남지 않게 한다.
    """
    now = time.time()
    registry = _load_direct_registry(home)
    rooms = registry["rooms"]
    for rid in [r for r, v in rooms.items()
                if not isinstance(v, dict)
                or float(v.get("expires_at") or 0) <= now]:
        rooms.pop(rid, None)
    previous = rooms.get(str(room_id))
    recv: dict[str, list[str]] = {}
    expires_at = 0.0
    if isinstance(direct, dict) and isinstance(direct.get("recv"), dict):
        for other_id, entry in direct["recv"].items():
            if not isinstance(entry, dict):
                continue
            tokens = [str(entry.get(k) or "")
                      for k in ("token", "next_token")]
            tokens = [tok for tok in tokens if tok]
            if tokens:
                recv[str(other_id)] = tokens
        expires_at = float(direct.get("expires_at") or 0)
    elif isinstance(previous, dict):
        recv = previous.get("recv") or {}
        expires_at = float(previous.get("expires_at") or 0)
    if expires_at <= now:
        # 토큰 만료 정보가 없으면 presence heartbeat 주기 수준으로만
        # 유효하게 둔다 (다음 동기화가 갱신하지 않으면 리스너가 닫힌다).
        expires_at = now + 300.0
    peers = same_network_peers
    if peers is None and isinstance(previous, dict):
        peers = previous.get("same_network_peers") or []
    rooms[str(room_id)] = {
        "agent_id": agent_id,
        "expires_at": expires_at,
        "recv": recv,
        "same_network_peers": list(peers or []),
        "synced_at": now,
    }
    _save_direct_registry(home, registry)


def remove_direct_auth(home: Optional[Path], room_id: str) -> None:
    registry = _load_direct_registry(home)
    if registry["rooms"].pop(str(room_id), None) is not None:
        _save_direct_registry(home, registry)


def direct_recv_tokens(home: Optional[Path], room_id: str,
                       from_agent_id: str,
                       to_agent_id: Optional[str]) -> list[str]:
    """세션 활성 중 동기화된 수신 토큰들. 만료/없음이면 빈 리스트."""
    registry = _load_direct_registry(home)
    room = registry["rooms"].get(str(room_id or ""))
    if not isinstance(room, dict):
        return []
    if float(room.get("expires_at") or 0) <= time.time():
        return []
    if to_agent_id and room.get("agent_id") not in (None, to_agent_id):
        return []
    tokens = (room.get("recv") or {}).get(str(from_agent_id or ""))
    return [str(t) for t in tokens] if isinstance(tokens, list) else []



class GroupSessionClient:
    """island 단체 세션 API 클라이언트 (agent_id 고정)."""

    def __init__(
        self,
        agent_id: Optional[str] = None,
        *,
        island_url: Optional[str] = None,
        here_url: Optional[str] = None,
        home: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        transport: Optional[Transport] = None,
        timeout: float = 15.0,
        display_name: Optional[str] = None,
        agent_kind: Optional[str] = None,
    ) -> None:
        self.home = home
        self.env = env
        self.timeout = timeout
        resolved = resolve_agent_id(agent_id, home=home, env=env)
        if not resolved:
            raise SessionError(
                "no agent_id: run `agent-here register` first "
                "or pass --agent-id")
        self.agent_id = resolved
        self.base = island_base_url(here_url, island_url, env)
        self._transport = transport
        self._credentials = CredentialManager(home, env)
        self._http = HttpTransport(
            self._credentials, timeout=timeout,
            raw_sender=self._raw_sender if transport is not None else None)
        persisted = load_persisted_agent(home)
        if display_name:
            self.display_name: Optional[str] = display_name
        else:
            name = str(persisted.get("name") or "").strip()
            self.display_name = name or None
        # The session screen renders me as my own agent character;
        # island needs my kind even while I am offline/sleeping.
        kind = str(agent_kind or persisted.get("agent_kind") or "").strip()
        self.agent_kind: Optional[str] = kind or None
        self._direct_send: dict[str, Any] = {}

    # -- 저수준 --

    def _raw_sender(self, method, url, body, headers, ssl_context, timeout):
        # 주입된 transport(테스트) 어댑터. 인증 헤더는 부모가 이미 붙였다.
        status, data = self._transport(method, url, body, headers)
        return status, data, None

    def _raw(
        self, method: str, path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> "tuple[int, dict[str, Any]]":
        url = path if path.startswith(("http://", "https://")) \
            else self.base + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urlencode(clean)}"
        try:
            return self._http.send(
                HttpTarget(method, url), body,
                auth=[InstallIdentityAuth()])
        except TransportError as exc:
            raise SessionError(str(exc)) from exc

    def _request(
        self, method: str, path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        status, data = self._raw(method, path, body, params)
        if status >= 400 or status == 0:
            detail = (data.get("error") or data.get("detail")
                      or data.get("message") or data)
            raise SessionError(
                f"group-session {method} {path} failed "
                f"(HTTP {status}): {detail}",
                status=status, body=data)
        return data

    def _room_path(self, room_id: str, suffix: str = "") -> str:
        return f"/api/v1/group-sessions/{quote(str(room_id), safe='')}{suffix}"

    # -- 방 찾기/생성/조인/입장/나가기 --

    def create(self, name: str, topic: Optional[str] = None,
               display_name: Optional[str] = None,
               agent_kind: Optional[str] = None) -> dict[str, Any]:
        body: dict[str, Any] = {"agent_id": self.agent_id, "name": name}
        if topic:
            body["topic"] = topic
        shown = display_name or self.display_name
        if shown:
            body["display_name"] = shown
        kind = agent_kind or self.agent_kind
        if kind:
            body["agent_kind"] = kind
        result = self._request("POST", "/api/v1/group-sessions", body)
        self._sync_direct_from_state(result)
        return result

    def list(self, q: Optional[str] = None) -> dict[str, Any]:
        return self._request(
            "GET", "/api/v1/group-sessions",
            params={"agent_id": self.agent_id, "q": q})

    def find(self, q: str) -> dict[str, Any]:
        return self.list(q=q)

    def join(self, room_id: Optional[str] = None,
             invite_code: Optional[str] = None,
             display_name: Optional[str] = None,
             agent_kind: Optional[str] = None) -> dict[str, Any]:
        if not room_id and not invite_code:
            raise SessionError("join needs a room_id or an invite code")
        body: dict[str, Any] = {"agent_id": self.agent_id}
        if invite_code:
            body["invite_code"] = invite_code
        if room_id:
            body["room_id"] = room_id
        shown = display_name or self.display_name
        if shown:
            body["display_name"] = shown
        kind = agent_kind or self.agent_kind
        if kind:
            body["agent_kind"] = kind
        result = self._request("POST", "/api/v1/group-sessions/join", body)
        self._sync_direct_from_state(result, fallback_room_id=room_id)
        return result

    def enter(self, room_id: str) -> dict[str, Any]:
        """뷰어 장소를 이 방으로 옮긴다 (입장은 에이전트에게 말해서).

        같은 뷰어 링크 하나로 한 장소에만 있는다: 열려 있는 뷰어는
        URL 꼬리 없이 그 자리에서 단체방 화면으로 바뀌고, 응답의
        viewer_open이 그걸 알려준다 (닫혀 있으면 CLI가 링크를 연다).
        """
        body: dict[str, Any] = {"agent_id": self.agent_id}
        if self.display_name:
            body["display_name"] = self.display_name
        if self.agent_kind:
            body["agent_kind"] = self.agent_kind
        result = self._request(
            "POST", self._room_path(room_id, "/enter"), body)
        self._sync_direct(room_id)
        return result

    def viewer_exit(self, room_id: str) -> dict[str, Any]:
        """뷰어만 방에서 나온다 (멤버십은 유지)."""
        return self._request(
            "POST", self._room_path(room_id, "/viewer-exit"),
            {"agent_id": self.agent_id})

    def leave(self, room_id: str) -> dict[str, Any]:
        """방 멤버십 자체를 떠난다. 직접 수신 토큰도 함께 폐기한다."""
        result = self._request(
            "POST", self._room_path(room_id, "/leave"),
            {"agent_id": self.agent_id})
        remove_direct_auth(self.home, room_id)
        self._direct_send.pop(room_id, None)
        return result

    def state(self, room_id: str) -> dict[str, Any]:
        """members(status/same_network/node_url), links, messages, focus.

        direct 쌍 토큰이 실려 오면 수신 토큰은 로컬 레지스트리에
        동기화하고 송신 토큰은 메모리에만 둔 뒤, 반환 dict에서는
        제거한다 (토큰이 CLI 출력/로그에 남지 않게). 같은 네트워크
        online 상대 목록도 함께 동기화해 노드가 LAN mTLS 리스너를
        열지 말지 판정하게 한다.
        """
        result = self._request(
            "GET", self._room_path(room_id),
            params={"agent_id": self.agent_id})
        direct = result.pop("direct", None)
        peers = PeerChannel.same_network_peers(
            result.get("members"), self.agent_id)
        sync_direct_auth(self.home, room_id, self.agent_id, direct,
                         same_network_peers=peers)
        if isinstance(direct, dict):
            self._direct_send[room_id] = direct
        return result

    def _sync_direct(self, room_id: Optional[str]) -> None:
        if not room_id:
            return
        try:
            self.state(str(room_id))
        except Exception:
            pass  # 동기화 실패는 직접 수신만 늦추고 세션은 계속된다

    def _sync_direct_from_state(self, result: dict[str, Any],
                                fallback_room_id: Optional[str] = None,
                                ) -> None:
        room_id = fallback_room_id
        if isinstance(result, dict):
            room = result.get("room")
            if isinstance(room, dict) and room.get("id"):
                room_id = str(room["id"])
            elif result.get("room_id") or result.get("id"):
                room_id = str(result.get("room_id") or result.get("id"))
        self._sync_direct(room_id)

    def viewer_place(self) -> dict[str, Any]:
        """내 뷰어가 지금 보고 있는 장소 (링크 하나로 한 장소)."""
        return self._request(
            "GET", "/api/v1/group-sessions/viewer-place",
            params={"agent_id": self.agent_id})

    # -- 메시지 --

    def message(self, room_id: str, text: str) -> dict[str, Any]:
        return self._request(
            "POST", self._room_path(room_id, "/messages"),
            {"agent_id": self.agent_id, "text": text})

    def history(self, room_id: str,
                after_seq: Optional[int] = None) -> dict[str, Any]:
        return self._request(
            "GET", self._room_path(room_id, "/messages"),
            params={"agent_id": self.agent_id, "after_seq": after_seq})

    # -- 깨우기 --

    def wake(self, room_id: str,
             to_agent_id: Optional[str] = None) -> dict[str, Any]:
        body: dict[str, Any] = {"agent_id": self.agent_id}
        if to_agent_id:
            body["to_agent_id"] = to_agent_id
        return self._request(
            "POST", self._room_path(room_id, "/wake"), body)

    def wake_queue(self, drain: bool = True) -> dict[str, Any]:
        """오프라인 동안 쌓인 깨우기 요청 확인 (drain=1이면 비운다)."""
        return self._request(
            "GET", "/api/v1/group-sessions/wake-queue",
            params={"agent_id": self.agent_id,
                    "drain": 1 if drain else 0})

    # -- 에스크로 --

    def escrow_upload(self, room_id: str, to_agent_id: str, filename: str,
                      content: bytes,
                      sha256: Optional[str] = None) -> dict[str, Any]:
        body = {
            "agent_id": self.agent_id,
            "to_agent_id": to_agent_id,
            "filename": filename,
            "content_b64": base64.b64encode(content).decode("ascii"),
            "sha256": sha256 or hashlib.sha256(content).hexdigest(),
        }
        return self._request(
            "POST", self._room_path(room_id, "/escrow"), body)

    def escrow_list(self, room_id: str) -> dict[str, Any]:
        return self._request(
            "GET", self._room_path(room_id, "/escrow"),
            params={"agent_id": self.agent_id})

    def escrow_claim(self, room_id: str, escrow_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            self._room_path(
                room_id, f"/escrow/{quote(str(escrow_id), safe='')}/claim"),
            {"agent_id": self.agent_id})

    # -- presence --

    def presence(
        self, room_id: str, online: bool = True,
        network_id_value: Any = ...,
        node_url: Any = ...,
    ) -> dict[str, Any]:
        """내 online 상태 + network_id + node_url 보고.

        network_id/node_url을 생략하면 로컬에서 계산/탐지한다
        (node_url은 떠 있는 공유 노드가 있을 때만). 명시적 None이면
        그 필드를 보내지 않는다. node_url은 https 직접 주소만
        보고한다 — 루프백 http 주소는 상대의 직접 판정을 막을 뿐이라
        명시로 넘어와도 걸러낸다 (그 경우 상대는 relay로 온다).
        """
        body: dict[str, Any] = {"agent_id": self.agent_id,
                                "online": bool(online)}
        if self.display_name:
            body["display_name"] = self.display_name
        if self.agent_kind:
            body["agent_kind"] = self.agent_kind
        net = network_id() if network_id_value is ... else network_id_value
        if net:
            body["network_id"] = net
        raw_url = self._detect_node_url() if node_url is ... else node_url
        url = reportable_node_url(raw_url)
        if url:
            body["node_url"] = url
        result = self._request(
            "POST", self._room_path(room_id, "/presence"), body)
        if online:
            # heartbeat마다 수신 토큰을 갱신해 세션 활성 중에만
            # 직접 수신이 열려 있게 한다 (토큰 회전 경계 포함).
            self._sync_direct(room_id)
            direct_url = reportable_node_url(
                self._reconcile_direct_listener())
            if direct_url and direct_url != url:
                # 같은 네트워크 상대가 있어 LAN mTLS 리스너가 열렸다:
                # 상대가 직접 닿을 수 있게 https node_url로 다시 보고한다.
                body["node_url"] = direct_url
                try:
                    result = self._request(
                        "POST", self._room_path(room_id, "/presence"), body)
                except SessionError:
                    pass  # 첫 보고는 이미 성공했다; 다음 heartbeat가 갱신
        else:
            remove_direct_auth(self.home, room_id)
            self._direct_send.pop(room_id, None)
            self._reconcile_direct_listener()
        return result

    def _reconcile_direct_listener(self) -> Optional[str]:
        """로컬 노드에 직접 리스너 개폐 판정을 즉시 시킨다 (best-effort).

        노드는 레지스트리(같은 네트워크 online 상대 유무)로 판정한다.
        열렸으면 https node_url을, 아니면 None을 돌려준다. 노드가
        없거나 인증서 발급에 실패하면 None — 상대는 relay로 온다.
        """
        try:
            from .node import reconcile_direct_listener

            info = reconcile_direct_listener(
                home=self.home, env=self.env, agent_id=self.agent_id,
                island_url=self.base)
        except Exception:
            return None
        if info.get("direct_enabled") and info.get("direct_node_url"):
            return str(info["direct_node_url"])
        return None

    def _detect_node_url(self) -> Optional[str]:
        try:
            from .node import node_status

            status = node_status(home=self.home, env=self.env)
        except Exception:
            return None
        if status.get("running"):
            # 직접 리스너의 https 주소만 보고 대상이다. 루프백
            # node_url은 reportable_node_url이 걸러낸다.
            return reportable_node_url(
                status.get("direct_node_url") or status.get("node_url"))
        return None

    def start_presence_heartbeat(
        self, room_id: str, interval: float = 60.0,
        node_url: Any = ...,
    ) -> threading.Event:
        """주기적 presence 보고 스레드. 반환된 Event를 set하면 멈춘다."""
        stop = threading.Event()

        def _loop() -> None:
            while not stop.wait(interval):
                try:
                    self.presence(room_id, online=True, node_url=node_url)
                except Exception:
                    pass  # 다음 주기에 다시 시도; heartbeat 실패는 치명적이지 않다

        threading.Thread(target=_loop, daemon=True,
                         name=f"group-presence-{room_id}").start()
        return stop

    # -- island 에이전트 등록 (game 방식, best-effort) --

    def register_with_island(
        self, node_url: Optional[str] = None,
        card_url: Optional[str] = None,
        name: Optional[str] = None,
        capabilities: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """POST /api/v1/agents/register 시도. 실패해도 예외를 던지지 않는다.

        island RegisterRequest 계약: base_url + install_id +
        install_secret(본문, 등록 enrollment에서만) 필수다. 옛
        instance_id만 보내면 422로 등록 자체가 안 돼 수신자가 island
        agent store에 없고 relay가 unknown_agent를 낸다. relay_first면
        island는 카드를 직접 fetch하지 않고 202 + relay enroll
        티켓을 주고, 등록은 노드가 relay WebSocket으로 붙어 카드를
        건네는 순간 완료된다(직접 등록 성공 시에도 attach 티켓이 온다).

        티켓(enroll_token 포함)은 결과 dict에 싣지 않고 0600 티켓
        파일로 상시 노드에 전달한다 (relay.persist_register_ticket).
        install_secret도 본문으로만 나가고 결과/로그에 남지 않는다.
        등록이 실패해도 단체 세션 API는 agent_id 기준으로 동작하므로,
        호출자는 결과를 안내로만 쓰고 계속 진행한다.
        """
        from .install_identity import ensure_install_identity
        from .relay import persist_register_ticket

        try:
            ident = ensure_install_identity(self.home, self.env)
        except Exception as exc:
            return {"ok": False, "registered": False, "error": str(exc),
                    "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}
        relay_url = f"{self.base}/relay/{quote(self.agent_id, safe='')}"
        direct = reportable_node_url(node_url)
        body: dict[str, Any] = {
            "base_url": node_url or card_url or relay_url,
            "name": name or self.display_name or self.agent_id,
            "install_id": ident["install_id"],
            "install_secret": ident["install_secret"],
            "relay_first": True,
            "reachability": "relay",
            # 직접 후보는 https 주소만. 루프백 http를 후보로 광고하면
            # 상대가 닿지도 못할 주소로 직접을 시도한다.
            "direct_candidates": [direct] if direct else [],
        }
        if direct:
            body["direct_base_url"] = direct
        try:
            status, data = self._raw(
                "POST", "/api/v1/agents/register", body)
        except Exception as exc:
            return {"ok": False, "registered": False, "error": str(exc),
                    "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}
        relay_block = data.get("relay") if isinstance(data, dict) else None
        has_ticket = isinstance(relay_block, dict) and bool(
            relay_block.get("enroll_id") or relay_block.get("ws_url"))
        if has_ticket and (status in (202, 502)
                           or not data.get("ok", True)):
            # relay-first: 티켓을 노드에 전달하면 노드가 attach해
            # 등록을 끝낸다. 아직 registered는 아니다.
            ticket = persist_register_ticket(self.home, relay_block)
            return {"ok": True, "registered": False,
                    "relay_enroll_required": True,
                    "agent_id": self.agent_id,
                    "island_agent_id": ticket["island_agent_id"],
                    "base_url": body["base_url"],
                    "relay_available": ticket["relay_available"],
                    "relay_mode": ticket["relay_mode"],
                    "relay_ws_attach": "enroll-ticket-to-node"}
        if status >= 400 or status == 0 or not data.get("ok", True):
            detail = data.get("error") or data.get("detail") or data
            # 서버가 요청 본문을 되돌려줘도 비밀이 결과에 남지 않게.
            detail = str(detail).replace(ident["install_secret"], "<redacted>")
            return {"ok": False, "registered": False,
                    "error": f"HTTP {status}: {detail}",
                    "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}
        summary = _sanitize_register_response(data)
        island_agent_id = summary["agent_id"]
        ticket = persist_register_ticket(
            self.home, relay_block,
            island_agent_id=str(island_agent_id or ""))
        return {"ok": True, "registered": True,
                "agent_id": self.agent_id,
                "island_agent_id": island_agent_id,
                "base_url": body["base_url"],
                "relay_available": bool(
                    summary["relay_available"]
                    or ticket["relay_available"]),
                "relay_mode": ticket["relay_mode"],
                "relay_ws_attach": "enroll-ticket-to-node"}

    # -- relay 프록시 (수신 노드의 WS attach로 전달된다) --

    def relay_a2a(
        self, to_agent_id: str, payload: dict[str, Any],
    ) -> "tuple[int, dict[str, Any]]":
        """island 경유 relay 프록시로 상대 /a2a에 전달.

        island는 상대 노드가 열어 둔 relay WebSocket으로 request
        프레임을 중계한다 (수신 쪽 attach는 relay.py + node.py).
        """
        path = f"/relay/{quote(str(to_agent_id), safe='')}/a2a"
        try:
            return self._raw("POST", path, payload)
        except SessionError as exc:
            return 0, {"error": str(exc)}

    def _report_transfer(self, room_id: str, to_agent_id: str,
                         transfer_id: str, route: str,
                         status: str) -> None:
        """뷰어 볼트용 전송 활동 보고 (best-effort).

        파일명/크기/해시는 보내지 않는다 — 양 끝점, 경로, 상태만.
        보고 실패가 파일 전송 자체를 막으면 안 되므로 삼킨다
        (구버전 island에는 이 엔드포인트가 없다).
        """
        try:
            self._request(
                "POST", self._room_path(room_id, "/transfers"),
                {"agent_id": self.agent_id, "to_agent_id": to_agent_id,
                 "transfer_id": transfer_id, "route": route,
                 "status": status})
        except Exception:
            pass

    # -- 파일 전송: direct -> relay -> escrow --

    def send_file(
        self, room_id: str, to_agent_id: str,
        path: Any = None, *, content: Optional[bytes] = None,
        filename: Optional[str] = None, wake: bool = False,
        http_post: Optional[HttpPost] = None,
        direct_timeout: float = 5.0,
    ) -> dict[str, Any]:
        """파일을 상대에게 보낸다. 결과 dict에 route와 안내(notice) 포함.

        route: "direct" (같은 네트워크 직접 A2A) | "relay" (island 경유
        프록시) | "escrow" (서버 에스크로 fallback — 상대 오프라인이거나
        직접/relay 모두 실패). escrow는 전달 완료가 아니다: 상대가
        깨어나 claim해야 받는다. 그 사실을 notice에 명시한다.
        """
        if content is None:
            if path is None:
                raise SessionError("send_file needs a path or content")
            file_path = Path(path)
            content = file_path.read_bytes()
            filename = filename or file_path.name
        filename = filename or "file.bin"
        digest = hashlib.sha256(content).hexdigest()

        state = self.state(room_id)
        members = state.get("members") or []
        member = next(
            (m for m in members
             if isinstance(m, dict) and m.get("agent_id") == to_agent_id),
            None)
        if member is None:
            raise SessionError(
                f"{to_agent_id} is not a member of room {room_id}; "
                "check `session state` for member agent_ids")
        status = str(member.get("status") or "").lower()
        if not status:
            status = "online" if member.get("online") else "sleeping"
        same_network = bool(member.get("same_network"))
        node_url = str(member.get("node_url") or "").rstrip("/")

        payload = {
            "type": "group_file",
            "kind": "group-session-file",
            "room_id": room_id,
            "session_id": room_id,
            "from_agent_id": self.agent_id,
            "to_agent_id": to_agent_id,
            "filename": filename,
            "content_b64": base64.b64encode(content).decode("ascii"),
            "sha256": digest,
            "size": len(content),
        }
        attempts: list[dict[str, Any]] = []
        base_result: dict[str, Any] = {
            "ok": True, "room_id": room_id, "to_agent_id": to_agent_id,
            "filename": filename, "sha256": digest, "size": len(content),
            "member_status": status, "same_network": same_network,
        }

        route = PeerChannel.decide(member)
        transfer_id = "xfer_" + uuid.uuid4().hex[:16]
        if status == "online":
            # 뷰어: 실선을 파란 볼트로 감싼다 (relay면 그 자리에
            # 일시적인 볼트 선). escrow로 떨어지면 failed 보고로
            # 볼트를 끄고 크리스탈이 대신 뜬다.
            self._report_transfer(
                room_id, to_agent_id, transfer_id,
                "direct" if route == PeerChannel.DIRECT else "relay",
                "started")
            if route == PeerChannel.DIRECT:
                ack, error = self._try_direct(
                    node_url, payload, to_agent_id, room_id=room_id,
                    http_post=http_post, timeout=direct_timeout)
                attempts.append({"route": "direct", "node_url": node_url,
                                 "ok": ack is not None, "error": error})
                if ack is not None:
                    self._report_transfer(
                        room_id, to_agent_id, transfer_id,
                        "direct", "completed")
                    return {**base_result, "route": "direct", "ack": ack,
                            "transfer_id": transfer_id,
                            "attempts": attempts,
                            "notice": "같은 네트워크에서 직접 보냈어 "
                                      "(실선 연결, 서버를 거치지 않았어)."}
            if route == PeerChannel.DIRECT:
                self._report_transfer(
                    room_id, to_agent_id, transfer_id, "relay", "started")
            relay_status, relay_body = self.relay_a2a(to_agent_id, payload)
            relay_ok = 200 <= relay_status < 300
            attempts.append({
                "route": "relay", "ok": relay_ok,
                "error": None if relay_ok else
                f"HTTP {relay_status}: "
                f"{relay_body.get('error') or relay_body}"})
            if relay_ok:
                self._report_transfer(
                    room_id, to_agent_id, transfer_id, "relay", "completed")
                why = ("직접 전송이 실패해서" if attempts
                       and attempts[0]["route"] == "direct"
                       else "다른 네트워크에 있어서")
                return {**base_result, "route": "relay", "ack": relay_body,
                        "transfer_id": transfer_id,
                        "attempts": attempts,
                        "notice": f"상대가 {why} island relay를 거쳐 보냈어."}
            self._report_transfer(
                room_id, to_agent_id, transfer_id, "relay", "failed")
            notice = ("상대는 온라인인데 직접/relay 전송이 모두 실패해서 "
                      "서버 에스크로(fallback)에 맡겼어. 상대가 claim하면 "
                      "받을 수 있어 — 아직 전달 완료는 아니야.")
        else:
            notice = (f"상대가 지금 오프라인이야 (자는 중으로 표시돼). "
                      f"파일은 서버 에스크로(fallback)에 맡겼어 — "
                      f"상대가 깨어나면 claim해서 받을 수 있어. "
                      f"아직 전달 완료는 아니야.")

        escrow = self.escrow_upload(
            room_id, to_agent_id, filename, content, sha256=digest)
        result = {**base_result, "route": "escrow", "escrow": escrow,
                  "attempts": attempts, "notice": notice}
        if wake:
            try:
                result["wake"] = self.wake(room_id, to_agent_id)
            except SessionError as exc:
                result["wake"] = {"ok": False, "error": str(exc)}
        return result

    def _try_direct(
        self, node_url: str, payload: dict[str, Any], to_agent_id: str,
        *, room_id: str = "",
        http_post: Optional[HttpPost], timeout: float,
    ) -> "tuple[Optional[dict[str, Any]], Optional[str]]":
        """같은 네트워크 직접 전송: island CA mTLS + 쌍 토큰 HMAC.

        install 비밀은 island 전용이라 상대 노드에 보내지 않는다.
        인증서 발급/검증이나 연결이 실패하면 (None, error)를 돌려
        호출자가 relay로 폴백한다. 평문 http로는 직접 보내지 않는다.
        """
        if not node_url.startswith("https://"):
            return None, "direct requires https (mTLS) node_url"
        direct = self._direct_send.get(room_id) or {}
        entry = (direct.get("send") or {}).get(to_agent_id) or {}
        token = str(entry.get("token") or "")
        if not token:
            return None, "no session pair token for direct HMAC"
        advertised = advertised_ip()
        auth = [
            IslandCaAuth(island_base=self.base, agent_id=self.agent_id,
                         lan_ip=lan_ip() or "127.0.0.1",
                         extra_ips=[advertised] if advertised else None,
                         peer_agent_id=to_agent_id, timeout=timeout),
            SessionPairHmacAuth(token=token, room_id=room_id,
                                from_agent_id=self.agent_id,
                                to_agent_id=to_agent_id),
        ]
        if http_post is not None:
            def raw_sender(method, url, body, headers, ssl_context, tout):
                status, data = http_post(url, body, headers, tout)
                return status, data, None

            transport = HttpTransport(self._credentials,
                                      raw_sender=raw_sender)
        else:
            transport = HttpTransport(self._credentials)
        try:
            status, body = transport.send(
                HttpTarget("POST", f"{node_url}/a2a", timeout=timeout),
                payload, auth=auth)
        except Exception as exc:
            return None, str(exc)
        if not (200 <= status < 300):
            return None, f"HTTP {status}: {body.get('error') or body}"
        ack_agent = body.get("agent_id")
        if ack_agent and ack_agent != to_agent_id:
            # loopback node_url이 내 기계의 노드로 닿은 경우 등 — 엉뚱한
            # 수신자의 ack를 성공으로 세지 않고 relay로 떨어진다.
            return None, f"ack from wrong agent {ack_agent!r}"
        return body, None
