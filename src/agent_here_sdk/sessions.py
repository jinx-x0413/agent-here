"""단체 세션(group session) 클라이언트 — island group-sessions API + 직접 A2A 파일 전송.

뷰어 링크 하나로 한 장소에 모이는 단체방을 SDK 명령으로 다룬다:
방 찾기/생성/조인, 입장(enter)/뷰어 나가기(viewer-exit)/탈퇴(leave),
메시지/히스토리, 깨우기(wake), 파일 전송, 오프라인 에스크로.

파일 전송 경로 판정 (send_file):
  1. 상대 online + 같은 네트워크(same_network, 서버 판정) + node_url 있음
     -> 상대 노드 {node_url}/a2a 로 직접 POST (실선 연결)
  2. 직접 실패 또는 다른 네트워크
     -> island 경유 relay 프록시 POST {island}/relay/{agent_id}/a2a
        (relay WebSocket attach는 미구현 — HTTP 프록시 fallback만 구현)
  3. 상대 sleeping/offline, 또는 relay까지 실패
     -> 서버 에스크로 업로드 + 오프라인 안내 문구 (fallback 명시)

island 베이스는 run 모드에서 here_url origin + "/island" (endpoints.py의
here_url에서 파생), dev 모드(RUN_MODE/config run_mode)에서는 개발용
island http://127.0.0.1:8001 직접이다. --island-url /
AGENT_HERE_ISLAND_URL 명시 지정이 그보다 우선한다.
인증은 공유 install identity 헤더(client.py와 같은 방식: Bearer secret +
X-Install-Id, relay.py의 X-Install-Secret도 함께). 비밀은 헤더로만 나가고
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
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, urlencode, urlsplit

from .endpoints import DEV_ISLAND_URL, load_endpoints, resolve_run_mode
from .install_identity import load_install_identity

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

CAPABILITIES = ["group-session", "a2a", "relay-fallback"]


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
    if resolve_run_mode(env=env) == "dev":
        return DEV_ISLAND_URL
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise SessionError(f"cannot derive island base from here_url: {url!r}")
    return f"{parts.scheme}://{parts.netloc}/island"


def auth_headers(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """공유 install identity 소유권 증명 헤더. 없으면 빈 dict.

    client.py._auth_headers와 같은 Bearer + X-Install-Id에, relay.py가
    쓰는 X-Install-Secret을 함께 실어 island의 어느 검증 경로든 통과하게
    한다. 비밀 값은 반환 dict 밖으로 로깅/출력하지 않는다.
    """
    try:
        ident = load_install_identity(home, env)
    except Exception:
        return {}
    if not ident:
        return {}
    return {
        "Authorization": f"Bearer {ident['install_secret']}",
        "X-Install-Id": ident["install_id"],
        "X-Install-Secret": ident["install_secret"],
    }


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
    """기본 경로로 나가는 인터페이스의 IPv4 주소 (패킷은 보내지 않는다)."""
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


def network_id(ip: Optional[str] = None) -> Optional[str]:
    """내 network_id. LAN 주소를 못 찾으면 None (전부 같은 망으로 오판 방지)."""
    addr = ip or lan_ip()
    if not addr:
        return None
    try:
        return network_id_for_ip(addr)
    except ValueError:
        return None


def local_node_url(port: int, bind: Optional[str] = None) -> str:
    """presence에 보고할 내 노드 주소.

    loopback 바인딩(기본)이면 127.0.0.1 주소 — 같은 기계에서만 직접
    닿고, 다른 기계가 이 주소로 보내면 그 기계 자신의 노드가 받을 수
    있으므로 수신 노드가 to_agent_id 불일치를 거부해 relay로 떨어진다.
    0.0.0.0 바인딩(NODE_BIND 명시 opt-in)일 때만 LAN 주소를 보고한다.
    """
    host = (bind or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", ""):
        host = lan_ip() or "127.0.0.1"
    return f"http://{host}:{port}"


# --- HTTP 전송 -------------------------------------------------------------

def _urllib_transport(
    method: str, url: str, body: Optional[dict[str, Any]],
    headers: dict[str, str], timeout: float = 15.0,
) -> "tuple[int, dict[str, Any]]":
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, _parse_json(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        return exc.code, _parse_json(raw)
    except Exception as exc:
        raise SessionError(f"cannot reach {url}: {exc}") from exc


def _parse_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"raw": raw[:500]}
    return data if isinstance(data, dict) else {"result": data}


def _http_post_json(
    url: str, payload: dict[str, Any], headers: dict[str, str],
    timeout: float,
) -> "tuple[int, dict[str, Any]]":
    return _urllib_transport("POST", url, payload, headers, timeout=timeout)


def _sanitize_register_response(data: dict[str, Any]) -> dict[str, Any]:
    """등록 응답에서 비밀(secret/token)을 걷어낸 요약만 남긴다."""
    relay = data.get("relay") if isinstance(data.get("relay"), dict) else {}
    return {
        "agent_id": data.get("agent_id") or data.get("id"),
        "relay_available": bool(
            relay.get("ws_url") or data.get("ws_url")
            or data.get("relay_url")),
    }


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

    # -- 저수준 --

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
        headers = auth_headers(self.home, self.env)
        if self._transport is not None:
            return self._transport(method, url, body, headers)
        return _urllib_transport(method, url, body, headers,
                                 timeout=self.timeout)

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
        return self._request("POST", "/api/v1/group-sessions", body)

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
        return self._request("POST", "/api/v1/group-sessions/join", body)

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
        return self._request(
            "POST", self._room_path(room_id, "/enter"), body)

    def viewer_exit(self, room_id: str) -> dict[str, Any]:
        """뷰어만 방에서 나온다 (멤버십은 유지)."""
        return self._request(
            "POST", self._room_path(room_id, "/viewer-exit"),
            {"agent_id": self.agent_id})

    def leave(self, room_id: str) -> dict[str, Any]:
        """방 멤버십 자체를 떠난다."""
        return self._request(
            "POST", self._room_path(room_id, "/leave"),
            {"agent_id": self.agent_id})

    def state(self, room_id: str) -> dict[str, Any]:
        """members(status/same_network/node_url), links, messages, focus."""
        return self._request(
            "GET", self._room_path(room_id),
            params={"agent_id": self.agent_id})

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
        그 필드를 보내지 않는다.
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
        url = self._detect_node_url() if node_url is ... else node_url
        if url:
            body["node_url"] = url
        return self._request(
            "POST", self._room_path(room_id, "/presence"), body)

    def _detect_node_url(self) -> Optional[str]:
        try:
            from .node import node_status

            status = node_status(home=self.home, env=self.env)
        except Exception:
            return None
        if status.get("running") and status.get("node_url"):
            return str(status["node_url"])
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

        카드 URL은 노드 주소(없으면 relay 주소)를 가리킨다. 등록이
        실패해도 단체 세션 API는 agent_id 기준으로 동작하므로, 호출자는
        결과를 안내로만 쓰고 계속 진행한다. 응답의 비밀은 버린다.
        relay WebSocket attach(/relay/ws)는 미구현 — relay는 HTTP
        프록시 fallback으로만 쓴다.
        """
        relay_url = f"{self.base}/relay/{quote(self.agent_id, safe='')}"
        # island RegisterRequest 계약: base_url 필수, relay_first면
        # island가 카드를 직접 fetch하지 않고 relay enroll 티켓을 준다.
        body: dict[str, Any] = {
            "base_url": node_url or relay_url,
            "name": name or self.display_name or self.agent_id,
            "instance_id": self.agent_id,
            "relay_first": True,
            "direct_candidates": [node_url] if node_url else [],
        }
        body = {k: v for k, v in body.items() if v is not None}
        try:
            status, data = self._raw(
                "POST", "/api/v1/agents/register", body)
        except Exception as exc:
            return {"ok": False, "registered": False, "error": str(exc),
                    "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}
        if status >= 400 or status == 0:
            detail = data.get("error") or data.get("detail") or data
            return {"ok": False, "registered": False,
                    "error": f"HTTP {status}: {detail}",
                    "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}
        summary = _sanitize_register_response(data)
        return {"ok": True, "registered": True,
                "agent_id": summary["agent_id"] or self.agent_id,
                "base_url": body["base_url"],
                "relay_available": summary["relay_available"],
                "relay_ws_attach": "not-implemented (HTTP proxy fallback)"}

    # -- relay 프록시 fallback --

    def relay_a2a(
        self, to_agent_id: str, payload: dict[str, Any],
    ) -> "tuple[int, dict[str, Any]]":
        """island 경유 relay 프록시로 상대 /a2a에 전달 (WS attach 미구현)."""
        path = f"/relay/{quote(str(to_agent_id), safe='')}/a2a"
        try:
            return self._raw("POST", path, payload)
        except SessionError as exc:
            return 0, {"error": str(exc)}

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

        if status == "online":
            if same_network and node_url:
                ack, error = self._try_direct(
                    node_url, payload, to_agent_id,
                    http_post=http_post, timeout=direct_timeout)
                attempts.append({"route": "direct", "node_url": node_url,
                                 "ok": ack is not None, "error": error})
                if ack is not None:
                    return {**base_result, "route": "direct", "ack": ack,
                            "attempts": attempts,
                            "notice": "같은 네트워크에서 직접 보냈어 "
                                      "(실선 연결, 서버를 거치지 않았어)."}
            relay_status, relay_body = self.relay_a2a(to_agent_id, payload)
            relay_ok = 200 <= relay_status < 300
            attempts.append({
                "route": "relay", "ok": relay_ok,
                "error": None if relay_ok else
                f"HTTP {relay_status}: "
                f"{relay_body.get('error') or relay_body}"})
            if relay_ok:
                why = ("직접 전송이 실패해서" if attempts[0]["route"] == "direct"
                       and len(attempts) > 1 else "다른 네트워크에 있어서")
                return {**base_result, "route": "relay", "ack": relay_body,
                        "attempts": attempts,
                        "notice": f"상대가 {why} island relay를 거쳐 보냈어."}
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
        *, http_post: Optional[HttpPost], timeout: float,
    ) -> "tuple[Optional[dict[str, Any]], Optional[str]]":
        post = http_post or _http_post_json
        headers = auth_headers(self.home, self.env)
        try:
            status, body = post(f"{node_url}/a2a", payload, headers, timeout)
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
