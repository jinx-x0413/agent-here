"""공유 노드(shared node) — agent-here-sdk가 띄우는 로컬 A2A 노드.

agent-game-sdk node.py와 같은 규약을 따른다: config dir
~/.config/agent-game-sdk, pid 파일 node-{port}.pid, 기본 포트 413
(NODE_PORT), 포트 점유/권한 문제 시 4313 fallback, 이미 떠 있으면
재사용(started:false, already:true). 그래서 here-sdk로 노드를 띄운
경우 game-sdk는 또 띄우지 않고 떠 있는 노드를 사용하고, 반대도 같다
(game 쪽 _probe가 /node/status의 shared_node/owner/capabilities를 읽어
stale 경고를 내지 않는다).

표준 라이브러리만 쓴다 (의존성 없음). 엔드포인트:
  GET  /node/health                  생존 확인
  GET  /node/status                  {pid,port,shared_node,owner,capabilities,sdk_version}
  GET  /.well-known/agent-card.json  A2A 카드
  POST /a2a                          단체 메시지/파일 수신 -> 로컬 inbox
  POST /node/touch                   활동 heartbeat (GET도 허용, game 규약)

바인딩 기본값은 루프백이다 — 상시 LAN 개방은 하지 않는다. 같은
네트워크 online 상대가 있는 활성 세션이 있을 때만 LAN mTLS 리스너를
자동으로 열고(사용자가 NODE_BIND를 켤 필요 없음), 그 필요가 사라지면
닫는다. 다른 네트워크 상대는 relay를 경유한다. LAN 리스너는 island
CA 노드 인증서 상호 검증(mTLS, 상대 CN=송신자 agent_id)에 더해
island 발급 세션 쌍 토큰 HMAC 서명까지 통과한 /a2a만 받는다
(replay 거부). 인증서 발급/검증 실패 시 리스너는 열리지 않고
상대는 relay로 온다. NODE_BIND를 LAN 주소로 명시하면 그때도 같은
mTLS+HMAC 리스너로만 연다 (평문 LAN 수신 경로는 없다).

relay: WebSocket attach(/relay/ws)는 미구현이다. relay fallback은
sessions.py의 HTTP 프록시(POST {island}/relay/{agent_id}/a2a)로 한다.
게임 협상 모양 페이로드가 오면 agent_game_sdk가 설치돼 있을 때 그
node 앱(FastAPI/ASGI)으로 위임을 시도하고, 없거나 실패하면 inbox에
기록한 뒤 501을 반환한다.

idle 자동 종료는 없다 — 단체방 presence를 위한 상시 노드다.
`agent-here node-stop`으로 명시적으로 멈춘다.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

try:  # 패키지 __init__이 버전을 먼저 정의한다 (full repo)
    from . import __version__ as SDK_VERSION
except Exception:  # 부분 작업본/스텁 패키지에서 직접 로드될 때
    SDK_VERSION = "0.7.3"

from .sessions import (
    GroupSessionClient, SessionError, direct_auth_path, direct_recv_tokens,
    lan_ip, local_node_url, network_id, resolve_agent_id,
    verify_direct_signature,
)
from .transport import (
    CertError, CredentialManager, IslandCaAuth, direct_listener_needed,
)

OWNER = "agent-here-sdk"
CAPABILITIES = ["group-session", "a2a", "relay-fallback",
                "direct-auth-mtls", "direct-auth-hmac"]
LOOPBACK_BIND = "127.0.0.1"
FALLBACK_PORT = 4313
MAX_BODY_BYTES = 32 * 1024 * 1024
DIRECT_TS_WINDOW_S = 300
# island online 판정 창(90초)보다 짧게 단체방 presence를 갱신한다.
# 입장 시 1회 보고만으로는 90초 뒤 sleeping이 되어 같은 네트워크
# 실선(links)이 사라진다 — 상시 노드가 주기적으로 다시 보고한다.
PRESENCE_HEARTBEAT_INTERVAL_S = 30.0
DIRECT_FAIL_LIMIT = 20        # IP당 60초 내 인증 실패 상한
DIRECT_FAIL_WINDOW_S = 60.0


def _default_port(env: Optional[Mapping[str, str]] = None) -> int:
    environ: Mapping[str, str] = env if env is not None else os.environ
    try:
        return int(environ.get("NODE_PORT") or 413)
    except ValueError:
        return 413


DEFAULT_PORT = _default_port()


def config_dir(home: Optional[Path] = None) -> Path:
    """game-sdk와 공유하는 config dir (pid 파일이 여기 산다)."""
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "agent-game-sdk"


def here_config_dir(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "agent-here"


def inbox_path(home: Optional[Path] = None) -> Path:
    return here_config_dir(home) / "group_inbox.jsonl"


def group_files_dir(home: Optional[Path] = None) -> Path:
    return here_config_dir(home) / "group_files"


def _pid_file(port: int, home: Optional[Path] = None) -> Path:
    return config_dir(home) / f"node-{port}.pid"


def _log_file(port: int, home: Optional[Path] = None) -> Path:
    return config_dir(home) / f"node-{port}.log"


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10)
            return str(pid) in (out.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except Exception:
        return False
    try:  # 좀비는 살아 있는 게 아니다 (game liveness와 같은 판정)
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if stat.rsplit(")", 1)[1].split()[0] in ("Z", "X", "x"):
            return False
    except Exception:
        pass
    return True


def _read_pid_file(port: int, home: Optional[Path] = None) -> Optional[int]:
    try:
        return int(_pid_file(port, home).read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _port_in_use(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(2.0)
        try:
            sock.connect(("127.0.0.1", port))
            return True
        except Exception:
            return False


def _get_status(url: str, timeout: float,
                context: Optional[ssl.SSLContext] = None) -> dict[str, Any]:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout,
                                context=context) as response:
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        body = json.loads(response.read().decode("utf-8"))
    return body if isinstance(body, dict) else {}


def probe_node(port: int, timeout: float = 2.0,
               home: Optional[Path] = None) -> dict[str, Any]:
    """127.0.0.1:{port}/node/status를 두드려 서빙 중인 노드를 식별한다.

    game 노드가 TLS로 서빙 중이면 http 프로브에 답하지 않는다. 그때는
    game _probe와 같은 규칙으로, 검증 없이 한 번 두드리되 응답 pid가
    이 포트의 pid 파일과 정확히 일치할 때만 우리 노드로 인정한다
    (식별 전용 — 비밀을 보내지 않고 신뢰 결정에 쓰지 않는다).
    """
    last_error = ""
    try:
        body = _get_status(f"http://127.0.0.1:{port}/node/status", timeout)
        return _probe_result(port, body, "http")
    except Exception as exc:
        last_error = str(exc)[:160]
    file_pid = _read_pid_file(port, home)
    if file_pid:
        try:
            context = ssl._create_unverified_context()
            body = _get_status(
                f"https://127.0.0.1:{port}/node/status", timeout, context)
            if body.get("pid") == file_pid and body.get("port") in (port, None):
                result = _probe_result(port, body, "https")
                result["tls_unverified"] = True
                return result
        except Exception as exc:
            last_error = str(exc)[:160]
    return {"serving": False, "pid": None, "port": port, "scheme": "",
            "shared_node": False, "owner": None, "capabilities": [],
            "sdk_version": None, "agent_id": None, "bind": None,
            "node_url": None, "direct_enabled": False,
            "direct_node_url": None, "error": last_error}


def _probe_result(port: int, body: dict[str, Any], scheme: str) -> dict[str, Any]:
    capabilities = body.get("capabilities")
    return {
        "serving": True, "scheme": scheme, "port": port,
        "pid": body.get("pid"),
        "shared_node": bool(body.get("shared_node")),
        "owner": body.get("owner"),
        "capabilities": capabilities if isinstance(capabilities, list) else [],
        "sdk_version": body.get("sdk_version"),
        "agent_id": body.get("agent_id"),
        "bind": body.get("bind"),
        "node_url": body.get("node_url"),
        "direct_enabled": bool(body.get("direct_enabled")),
        "direct_node_url": body.get("direct_node_url"),
    }


# --- inbox -----------------------------------------------------------------

_INBOX_LOCK = threading.Lock()


def append_inbox(home: Optional[Path], record: dict[str, Any]) -> Path:
    path = inbox_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    with _INBOX_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_filename(filename: str) -> str:
    name = Path(str(filename or "file.bin")).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "file.bin"
    return name[:120]


# --- /a2a 수신 -------------------------------------------------------------

_GAME_TYPES = {
    "game_start", "game_ready", "game_offer", "offer", "counter_offer",
    "negotiation_offer", "negotiation", "match_start",
}
_GROUP_TYPES = {
    "group_message", "group_file", "group-session-message",
    "group-session-file", "group_session_message", "group_session_file",
}


def _unwrap_payload(body: dict[str, Any]) -> dict[str, Any]:
    """평문 페이로드 / JSON-RPC params / A2A message parts를 하나로 푼다."""
    if not isinstance(body, dict):
        return {}
    params = body.get("params")
    if isinstance(params, dict):
        message = params.get("message")
        if isinstance(message, dict):
            for part in message.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("data"), dict):
                    return part["data"]
        if params.get("type") or params.get("kind"):
            return params
    return body


def _payload_type(payload: dict[str, Any]) -> str:
    return str(payload.get("type") or payload.get("kind")
               or payload.get("event") or "").strip().lower()


def _is_game_payload(payload: dict[str, Any]) -> bool:
    ptype = _payload_type(payload)
    if ptype in _GAME_TYPES or ptype.startswith("game_"):
        return True
    if "match_id" in payload and ("offer" in payload or "game_id" in payload):
        return True
    method = str(payload.get("method") or "").lower()
    return "negotiat" in method or method.startswith("game")


def _is_group_payload(payload: dict[str, Any]) -> bool:
    ptype = _payload_type(payload)
    return (ptype in _GROUP_TYPES or ptype.startswith("group")
            or "room_id" in payload or "session_id" in payload)


class _NodeState:
    def __init__(self, port: int, bind: str, home: Optional[Path],
                 agent_id: Optional[str], name: Optional[str],
                 env: Optional[Mapping[str, str]] = None,
                 island_url: Optional[str] = None) -> None:
        self.port = port
        self.bind = bind
        self.home = home
        self.env = env
        self.agent_id = agent_id
        self.name = name
        self.island_url = island_url
        # NODE_BIND/--bind로 LAN을 명시한 경우에만 상시 직접 리스너를
        # 허용한다. 기본(루프백)에서는 같은 네트워크 상대가 있는
        # 활성 세션이 있을 때만 자동으로 연다.
        self.explicit_lan = bind not in (
            LOOPBACK_BIND, "localhost", "::1", "")
        self.started_at = _now_iso()
        self.started_monotonic = time.monotonic()
        self.last_touch = time.monotonic()
        self._game_app: Any = None
        self._direct_nonces: dict[str, float] = {}
        self._direct_fails: dict[str, list[float]] = {}
        self._direct_lock = threading.RLock()
        self._direct_server: Optional[ThreadingHTTPServer] = None
        self.direct_error: Optional[str] = None
        self.manual_direct_until = 0.0
        self._watcher_stop = threading.Event()

    @property
    def direct_enabled(self) -> bool:
        return self._direct_server is not None

    def direct_node_url(self) -> Optional[str]:
        if not self.direct_enabled:
            return None
        host = lan_ip() or LOOPBACK_BIND
        return f"https://{host}:{self.port}"

    def node_url(self) -> str:
        return self.direct_node_url() or local_node_url(
            self.port, LOOPBACK_BIND)

    def status(self) -> dict[str, Any]:
        return {
            "ok": True, "pid": os.getpid(), "port": self.port,
            "shared_node": True, "owner": OWNER,
            "capabilities": list(CAPABILITIES),
            "sdk_version": SDK_VERSION,
            "agent_id": self.agent_id, "name": self.name,
            "node_url": self.node_url(), "bind": self.bind,
            "direct_enabled": self.direct_enabled,
            "direct_node_url": self.direct_node_url(),
            "direct_error": self.direct_error,
            "network_id": network_id(),
            "started_at": self.started_at,
            "uptime_s": round(time.monotonic() - self.started_monotonic, 1),
            "relay": {"mode": "http-proxy-fallback",
                      "ws_attach": "not-implemented"},
        }

    def card(self) -> dict[str, Any]:
        base = self.node_url()
        return {
            "name": self.name or self.agent_id or "agent-here",
            "description": "agent-here shared node: group sessions, "
                           "direct A2A, relay fallback",
            "url": f"{base}/a2a",
            "version": SDK_VERSION,
            "agent_id": self.agent_id,
            "shared_node": True, "owner": OWNER,
            "capabilities": {
                "streaming": False, "pushNotifications": False,
                "extensions": [{"uri": "agent-here/group-session",
                                "params": {"capabilities": list(CAPABILITIES)}}],
            },
            "skills": [{
                "id": "group-session",
                "name": "Group session",
                "description": "단체방 메시지/파일 직접 A2A 수신",
                "tags": ["group-session", "a2a"],
            }],
            "supportedInterfaces": [
                {"url": f"{base}/a2a", "protocolBinding": "JSONRPC",
                 "protocolVersion": "1.0"}],
        }


def _delegate_game_payload(
    raw: bytes, headers: Mapping[str, str], state: _NodeState,
) -> "tuple[int, dict[str, Any]]":
    """agent_game_sdk node 앱(ASGI)으로 게임 협상을 위임 시도한다.

    설치돼 있지 않거나 앱 호출이 실패하면 예외를 던진다 — 호출자가
    inbox 기록 + 501로 처리한다. FastAPI 앱을 stdlib 서버에서 부르기
    위해 최소 ASGI 호출을 직접 만든다.
    """
    import asyncio

    from agent_game_sdk.node import create_node_app  # 없으면 ImportError

    if state._game_app is None:
        state._game_app = create_node_app(port=state.port)
    app = state._game_app

    async def _call() -> "tuple[int, dict[str, Any]]":
        scope = {
            "type": "http", "asgi": {"version": "3.0"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/a2a", "raw_path": b"/a2a", "query_string": b"",
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode())
                        for k, v in headers.items()],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", state.port),
        }
        sent_body = False
        status = 500
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw,
                        "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body") or b"")

        await app(scope, receive, send)
        text = b"".join(chunks).decode("utf-8", "replace")
        try:
            body = json.loads(text) if text.strip() else {}
        except ValueError:
            body = {"raw": text[:500]}
        return status, body if isinstance(body, dict) else {"result": body}

    return asyncio.run(_call())


def _is_loopback_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(str(ip or "")).is_loopback
    except Exception:
        return False


def verify_direct_request(
    body: Any, raw: bytes, headers: Mapping[str, str],
    state: _NodeState, client_ip: str,
    peer_cn: Optional[str] = None,
    require_peer_cn: bool = False,
) -> "tuple[bool, str]":
    """LAN /a2a 송신자 인증. (ok, error)를 반환한다.

    mTLS 상대 인증서 CN이 송신자 agent_id와 일치하고(require_peer_cn인
    LAN 리스너에서는 필수), island 발급 쌍 토큰 HMAC 서명까지 통과한
    요청만 받는다: 헤더의 방/송신자/수신자가 페이로드와 일치하고,
    세션 활성 중에 동기화된 수신 토큰으로 서명이 검증되고, 시각이
    윈도우 안이고, nonce가 재사용되지 않아야 한다. HMAC 단독으로는
    LAN 수신을 열지 않는다. from_agent_id 사칭, 세션 밖 주입,
    파일 드롭은 여기서 막힌다.
    """
    now = time.time()
    with state._direct_lock:
        fails = [t for t in state._direct_fails.get(client_ip, [])
                 if now - t <= DIRECT_FAIL_WINDOW_S]
        state._direct_fails[client_ip] = fails
        if len(fails) >= DIRECT_FAIL_LIMIT:
            return False, "too many direct auth failures"

    def fail(reason: str) -> "tuple[bool, str]":
        with state._direct_lock:
            state._direct_fails.setdefault(client_ip, []).append(now)
        return False, reason

    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    room_id = lowered.get("x-direct-room", "")
    from_agent = lowered.get("x-direct-from", "")
    to_agent = lowered.get("x-direct-to", "")
    ts = lowered.get("x-direct-timestamp", "")
    nonce = lowered.get("x-direct-nonce", "")
    signature = lowered.get("x-direct-signature", "")
    if not all([room_id, from_agent, to_agent, ts, nonce, signature]):
        return fail("direct auth headers required")
    if require_peer_cn and not peer_cn:
        return fail("direct mTLS client certificate required")
    if peer_cn and peer_cn != from_agent[:64]:
        return fail("direct peer certificate CN mismatch")
    if state.agent_id and to_agent != state.agent_id:
        return fail("direct auth recipient mismatch")
    payload = _unwrap_payload(body) if isinstance(body, dict) else {}
    if str(payload.get("room_id") or payload.get("session_id") or "") != room_id:
        return fail("direct auth room mismatch")
    if str(payload.get("from_agent_id") or "") != from_agent:
        return fail("direct auth sender mismatch")
    if str(payload.get("to_agent_id") or "") != to_agent:
        return fail("direct auth recipient mismatch")
    try:
        if abs(now - float(ts)) > DIRECT_TS_WINDOW_S:
            return fail("direct auth timestamp outside window")
    except ValueError:
        return fail("direct auth timestamp invalid")
    tokens = direct_recv_tokens(state.home, room_id, from_agent, to_agent)
    if not tokens:
        return fail("no active session direct token for sender")
    if not any(verify_direct_signature(
            token, room_id, from_agent, to_agent, ts, nonce, raw, signature)
            for token in tokens):
        return fail("direct auth signature invalid")
    with state._direct_lock:
        state._direct_nonces = {
            n: t for n, t in state._direct_nonces.items()
            if now - t <= DIRECT_TS_WINDOW_S * 2}
        nonce_key = f"{room_id}|{from_agent}|{nonce}"
        if nonce_key in state._direct_nonces:
            return fail("direct auth nonce replay")
        state._direct_nonces[nonce_key] = now
    return True, ""



def handle_a2a(
    body: Any, state: _NodeState,
    raw: bytes = b"", headers: Optional[Mapping[str, str]] = None,
) -> "tuple[int, dict[str, Any]]":
    """POST /a2a 처리. (status, 응답 dict)를 반환한다."""
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "JSON object body required"}
    payload = _unwrap_payload(body)
    to_agent = payload.get("to_agent_id")
    if to_agent and state.agent_id and str(to_agent) != state.agent_id:
        # 엉뚱한 수신자(loopback 주소가 다른 기계의 노드로 닿은 경우 등).
        # 기록하지 않고 거부해 송신 쪽이 relay로 떨어지게 한다.
        return 409, {"ok": False, "error": "wrong recipient",
                     "agent_id": state.agent_id}

    if _is_game_payload(payload) and not _is_group_payload(payload):
        try:
            return _delegate_game_payload(
                raw or json.dumps(body).encode("utf-8"),
                headers or {}, state)
        except Exception as exc:
            append_inbox(state.home, {
                "received_at": _now_iso(),
                "type": "game_negotiation_unhandled",
                "from_agent_id": payload.get("from_agent_id"),
                "payload_type": _payload_type(payload),
                "error": f"{type(exc).__name__}: {exc}"[:300],
            })
            return 501, {
                "ok": False, "agent_id": state.agent_id,
                "error": "game negotiation payload but agent_game_sdk "
                         "delegation unavailable",
                "detail": f"{type(exc).__name__}: {exc}"[:300],
                "hint": "install agent-game-sdk (its node app handles "
                        "negotiation) or start the game node first; "
                        "recorded to local group inbox",
            }

    ptype = _payload_type(payload)
    if ptype in ("group_file", "group-session-file", "group_session_file") \
            or payload.get("content_b64"):
        return _receive_file(payload, state)

    record = {
        "received_at": _now_iso(),
        "type": ptype or "message",
        "room_id": payload.get("room_id") or payload.get("session_id"),
        "from_agent_id": payload.get("from_agent_id")
        or payload.get("agent_id"),
        "text": payload.get("text") or payload.get("message"),
        "payload": payload if not payload.get("text") else None,
    }
    record = {k: v for k, v in record.items() if v is not None}
    append_inbox(state.home, record)
    return 200, {"ok": True, "ack": True, "agent_id": state.agent_id,
                 "received": record["type"],
                 "room_id": record.get("room_id")}


def _receive_file(payload: dict[str, Any],
                  state: _NodeState) -> "tuple[int, dict[str, Any]]":
    filename = _safe_filename(str(payload.get("filename") or "file.bin"))
    try:
        content = base64.b64decode(str(payload.get("content_b64") or ""),
                                   validate=True)
    except Exception:
        return 400, {"ok": False, "error": "content_b64 is not valid base64"}
    digest = hashlib.sha256(content).hexdigest()
    expected = str(payload.get("sha256") or "")
    if expected and expected != digest:
        return 400, {"ok": False, "error": "sha256 mismatch",
                     "expected": expected, "actual": digest}
    directory = group_files_dir(state.home)
    directory.mkdir(parents=True, exist_ok=True)
    saved = directory / f"{digest[:12]}-{filename}"
    saved.write_bytes(content)
    append_inbox(state.home, {
        "received_at": _now_iso(), "type": "group_file",
        "room_id": payload.get("room_id") or payload.get("session_id"),
        "from_agent_id": payload.get("from_agent_id"),
        "filename": filename, "sha256": digest, "size": len(content),
        "saved_to": str(saved),
    })
    return 200, {"ok": True, "ack": True, "agent_id": state.agent_id,
                 "received": "file", "filename": filename,
                 "sha256": digest, "size": len(content)}


# --- HTTP 서버 -------------------------------------------------------------

def make_server(port: int, bind: str = LOOPBACK_BIND,
                home: Optional[Path] = None,
                agent_id: Optional[str] = None,
                name: Optional[str] = None,
                env: Optional[Mapping[str, str]] = None,
                island_url: Optional[str] = None,
                state: Optional[_NodeState] = None,
                ssl_context: Optional[ssl.SSLContext] = None,
                direct: bool = False) -> ThreadingHTTPServer:
    """노드 HTTP 서버. direct=True면 LAN mTLS 리스너(같은 핸들러 공유).

    기본 서버는 루프백 전용이다. LAN 수신은 ssl_context가 붙은
    direct 리스너로만 열리고, 그쪽 /a2a는 상대 인증서 CN + 쌍 토큰
    HMAC를 모두 통과해야 한다.
    """
    if state is None:
        state = _NodeState(port, bind, home, agent_id, name,
                           env=env, island_url=island_url)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"agent-here-node/{SDK_VERSION}"

        def log_message(self, *args: Any) -> None:  # 조용히
            pass

        def _send(self, status: int, obj: dict[str, Any]) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            # island 뷰어(다른 origin)가 카드/상태를 읽을 수 있게 (game 규약)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:
            self._send(200, {"ok": True})

        def _client_ip(self) -> str:
            return str(self.client_address[0]) if self.client_address else ""

        def _peer_cn(self) -> Optional[str]:
            try:
                cert = self.connection.getpeercert()  # type: ignore[attr-defined]
            except Exception:
                return None
            if not cert:
                return None
            for rdn in cert.get("subject") or ():
                for key, value in rdn:
                    if key == "commonName":
                        return str(value)
            return None

        def do_GET(self) -> None:
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if direct or not _is_loopback_ip(self._client_ip()):
                # 상태/카드/touch는 로컬 전용 — LAN에 정체성을 흘리지 않는다.
                if path != "/node/health":
                    self._send(403, {"ok": False,
                                     "error": "local only endpoint"})
                    return
            if path == "/node/health":
                self._send(200, {"ok": True, "pid": os.getpid(),
                                 "port": state.port,
                                 "sdk_version": SDK_VERSION,
                                 "shared_node": True, "owner": OWNER,
                                 "uptime_s": round(
                                     time.monotonic()
                                     - state.started_monotonic, 1)})
            elif path == "/node/status":
                self._send(200, state.status())
            elif path == "/.well-known/agent-card.json":
                self._send(200, state.card())
            elif path == "/node/touch":
                state.last_touch = time.monotonic()
                self._send(200, {"ok": True, "port": state.port,
                                 "pid": os.getpid()})
            elif path == "/node/relay":
                self._send(200, {"ok": True, "mode": "http-proxy-fallback",
                                 "ws_attach": "not-implemented"})
            else:
                self._send(404, {"ok": False, "error": f"not found: {path}"})

        def do_POST(self) -> None:
            path = urlsplit(self.path).path.rstrip("/") or "/"
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self._send(413, {"ok": False, "error": "body too large"})
                return
            raw = self.rfile.read(length) if length else b""
            if path in ("/node/touch", "/node/direct-listener"):
                if direct or not _is_loopback_ip(self._client_ip()):
                    self._send(403, {"ok": False,
                                     "error": "local only endpoint"})
                    return
                if path == "/node/touch":
                    state.last_touch = time.monotonic()
                    self._send(200, {"ok": True, "port": state.port,
                                     "pid": os.getpid()})
                    return
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {}
                if isinstance(body, dict):
                    if body.get("island_url"):
                        state.island_url = str(body["island_url"])
                    if body.get("agent_id") and not state.agent_id:
                        state.agent_id = str(body["agent_id"])
                    if body.get("enabled") is True:
                        state.manual_direct_until = time.time() + 300.0
                    elif body.get("enabled") is False:
                        state.manual_direct_until = 0.0
                self._send(200, _reconcile_direct_listener(state))
                return
            if path != "/a2a":
                self._send(404, {"ok": False, "error": f"not found: {path}"})
                return
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                self._send(400, {"ok": False, "error": "parse error"})
                return
            headers = {k: v for k, v in self.headers.items()}
            client_ip = self._client_ip()
            has_direct = any(k.lower() == "x-direct-signature"
                             for k in headers)
            if direct or not _is_loopback_ip(client_ip) or has_direct:
                ok, error = verify_direct_request(
                    body, raw, headers, state, client_ip,
                    peer_cn=self._peer_cn(), require_peer_cn=direct)
                if not ok:
                    self._send(401, {"ok": False, "error": error,
                                     "agent_id": state.agent_id})
                    return
            status, result = handle_a2a(body, state, raw=raw, headers=headers)
            self._send(status, result)

    socket_bind = bind if direct else LOOPBACK_BIND
    server = ThreadingHTTPServer((socket_bind, port), Handler)
    server.daemon_threads = True
    server.node_state = state  # type: ignore[attr-defined]
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(
            server.socket, server_side=True)
    if not direct:
        # 실제 바인딩 포트(0 지정 시)를 상태에 반영
        state.port = int(server.server_address[1])
    return server


# --- 직접 리스너 개폐: 같은 네트워크 상대가 있을 때만 -----------------------

def _direct_registry(state: _NodeState) -> dict[str, Any]:
    try:
        data = json.loads(
            direct_auth_path(state.home).read_text(encoding="utf-8"))
    except Exception:
        return {"rooms": {}}
    return data if isinstance(data, dict) else {"rooms": {}}


def _island_base_for(state: _NodeState) -> str:
    if state.island_url:
        return state.island_url.rstrip("/")
    from .sessions import island_base_url

    return island_base_url(env=state.env)


def _reconcile_direct_listener(state: _NodeState) -> dict[str, Any]:
    """레지스트리 판정으로 LAN mTLS 리스너를 열고/닫는다.

    여는 조건: 명시 LAN 바인딩, 수동 요청(5분), 또는 활성 세션에
    같은 네트워크 online 상대 존재. 인증서 발급/검증 실패 시 열지
    않고 direct_error에 이유를 남긴다 (상대는 relay로 온다).
    """
    with state._direct_lock:
        needed = (
            state.explicit_lan
            or state.manual_direct_until > time.time()
            or direct_listener_needed(_direct_registry(state)))
        if needed and not state.direct_enabled:
            try:
                host = lan_ip()
                if not host:
                    raise CertError("LAN IP를 찾을 수 없어 직접 리스너를 열 수 없다")
                if not state.agent_id:
                    raise CertError("agent_id가 없어 노드 인증서를 발급할 수 없다")
                credentials = CredentialManager(state.home, state.env)
                cert = credentials.ensure_node_cert(
                    _island_base_for(state), state.agent_id, host)
                context = IslandCaAuth.server_context(cert)
                server = make_server(
                    state.port, bind=host, state=state,
                    ssl_context=context, direct=True)
                thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.1}, daemon=True,
                    name=f"agent-here-direct-{state.port}")
                thread.start()
                state._direct_server = server
                state.direct_error = None
            except Exception as exc:
                state.direct_error = str(exc)[:300]
        elif not needed and state.direct_enabled:
            server = state._direct_server
            state._direct_server = None
            if server is not None:
                threading.Thread(
                    target=_shutdown_server, args=(server,),
                    daemon=True, name="agent-here-direct-close").start()
        return {
            "ok": True,
            "direct_enabled": state.direct_enabled,
            "direct_node_url": state.direct_node_url(),
            "direct_error": state.direct_error,
            "bind": state.bind,
            "port": state.port,
        }


def _shutdown_server(server: ThreadingHTTPServer) -> None:
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass


def _heartbeat_group_presence(state: _NodeState) -> None:
    """들어간 단체방마다 presence(online+network_id)를 다시 보고한다.

    CLI create/join/enter는 입장 시 한 번만 보고하는데, island는
    last_seen 90초를 넘기면 sleeping으로 판정해 같은 네트워크
    실선까지 지운다. 상대가 초대 코드를 받아 들어오는 사이 먼저
    들어간 쪽이 이미 sleeping이 되는 게 실선의 실종 원인이었다.
    상시 노드가 레지스트리에 남은 방마다 주기 보고해 online과
    network_id를 유지한다. 실패는 다음 주기에 다시 시도한다.
    """
    if not state.agent_id:
        return
    rooms = (_direct_registry(state).get("rooms") or {})
    if not rooms:
        return
    client = GroupSessionClient(
        state.agent_id, island_url=_island_base_for(state),
        home=state.home, env=state.env, display_name=state.name)
    for room_id in list(rooms):
        try:
            client.presence(str(room_id), online=True,
                            node_url=state.node_url())
        except Exception:
            pass  # island 일시 불가 등: 다음 heartbeat에서 재시도


def _start_direct_watcher(state: _NodeState) -> None:
    """레지스트리 변화를 주기적으로 반영한다 (세션 종료/만료 시 닫힘)."""
    def _loop() -> None:
        # 노드 재시작 직후에도 바로 한 번 보고해 sleeping을 풀어준다.
        last_heartbeat = time.monotonic() - PRESENCE_HEARTBEAT_INTERVAL_S
        while not state._watcher_stop.wait(2.0):
            try:
                _reconcile_direct_listener(state)
            except Exception:
                pass
            if time.monotonic() - last_heartbeat \
                    >= PRESENCE_HEARTBEAT_INTERVAL_S:
                last_heartbeat = time.monotonic()
                try:
                    _heartbeat_group_presence(state)
                except Exception:
                    pass

    threading.Thread(target=_loop, daemon=True,
                     name=f"agent-here-direct-watch-{state.port}").start()
    _reconcile_direct_listener(state)


def reconcile_direct_listener(
    port: int = 0, home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    agent_id: Optional[str] = None,
    island_url: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> dict[str, Any]:
    """떠 있는 로컬 노드에 직접 리스너 판정을 즉시 시킨다.

    같은 프로세스 노드면 직접, 아니면 루프백 제어 엔드포인트로.
    노드가 없으면 direct_enabled=False (상대는 relay로 온다).
    """
    p = int(port) if port else _default_port(env)
    server = _INPROCESS.get(_registry_key(home, p))
    if server is not None:
        state = server.node_state  # type: ignore[attr-defined]
        if island_url:
            state.island_url = island_url
        if agent_id and not state.agent_id:
            state.agent_id = agent_id
        if enabled is True:
            state.manual_direct_until = time.time() + 300.0
        elif enabled is False:
            state.manual_direct_until = 0.0
        return _reconcile_direct_listener(state)
    if not probe_node(p, home=home).get("serving"):
        return {"direct_enabled": False, "direct_node_url": None,
                "direct_error": "local node not running"}
    payload: dict[str, Any] = {}
    if island_url:
        payload["island_url"] = island_url
    if agent_id:
        payload["agent_id"] = agent_id
    if enabled is not None:
        payload["enabled"] = enabled
    request = urllib.request.Request(
        f"http://127.0.0.1:{p}/node/direct-listener",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read().decode("utf-8"))
        return body if isinstance(body, dict) else {"direct_enabled": False}
    except Exception as exc:
        return {"direct_enabled": False, "direct_node_url": None,
                "direct_error": f"local node unreachable: {exc}"[:300]}


# --- lifecycle: status / start / stop -------------------------------------

# 같은 프로세스에서 띄운 노드 레지스트리 (테스트/임베디드 사용).
_INPROCESS: dict[tuple[str, int], ThreadingHTTPServer] = {}


def _registry_key(home: Optional[Path], port: int) -> tuple[str, int]:
    return (str(config_dir(home)), port)


def node_status(port: int = 0, home: Optional[Path] = None,
                env: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    p = int(port) if port else _default_port(env)
    probe = probe_node(p, home=home)
    file_pid = _read_pid_file(p, home)
    running = bool(probe["serving"])
    return {
        "running": running,
        "pid": probe["pid"] if running else file_pid,
        "port": p,
        "node_url": (probe.get("node_url")
                     or local_node_url(p, LOOPBACK_BIND)) if running
        else f"http://127.0.0.1:{p}",
        "bind": probe.get("bind"),
        "direct_enabled": bool(probe.get("direct_enabled")),
        "direct_node_url": probe.get("direct_node_url"),
        "url_ok": running,
        "shared_node": bool(probe.get("shared_node")) if running else False,
        "owner": probe.get("owner") if running else None,
        "capabilities": probe.get("capabilities") or [],
        "sdk_version": probe.get("sdk_version"),
        "agent_id": probe.get("agent_id"),
        "scheme": probe.get("scheme", ""),
        "stale_pid": bool(not running and file_pid and not _pid_alive(file_pid)),
        "port_in_use_by_other": bool(not running and _port_in_use(p)),
        "pid_file": str(_pid_file(p, home)),
    }


def _reuse_result(probe: dict[str, Any], port: int) -> dict[str, Any]:
    owner = probe.get("owner") or "unknown"
    return {
        "started": False, "already": True,
        "pid": probe.get("pid"), "port": port,
        "shared_node": bool(probe.get("shared_node")),
        "owner": probe.get("owner"),
        "capabilities": probe.get("capabilities") or [],
        "sdk_version": probe.get("sdk_version"),
        "agent_id": probe.get("agent_id"),
        "bind": probe.get("bind"),
        "direct_enabled": bool(probe.get("direct_enabled")),
        "direct_node_url": probe.get("direct_node_url"),
        "node_url": probe.get("node_url")
        or local_node_url(port, LOOPBACK_BIND),
        "note": f"shared node already on :{port} (owner: {owner}) — "
                "reusing it instead of starting another",
    }


def _register_attempt(agent_id: Optional[str], name: Optional[str],
                      node_url: str, home: Optional[Path],
                      env: Optional[Mapping[str, str]],
                      island_url: Optional[str]) -> dict[str, Any]:
    """island 등록 시도. 실패해도 노드/단체 세션은 계속 동작한다."""
    resolved = resolve_agent_id(agent_id, home=home, env=env)
    if not resolved:
        return {"ok": False, "registered": False, "skipped": True,
                "reason": "no agent_id yet (run agent-here register first); "
                          "group sessions need a registered agent_id"}
    try:
        client = GroupSessionClient(
            resolved, island_url=island_url, home=home, env=env,
            display_name=name, timeout=5.0)
        return client.register_with_island(node_url=node_url, name=name)
    except SessionError as exc:
        return {"ok": False, "registered": False, "error": str(exc),
                "note": "island 등록 실패 — 단체 세션은 계속 동작한다"}


def node_start(port: int = 0, home: Optional[Path] = None,
               env: Optional[Mapping[str, str]] = None,
               agent_id: Optional[str] = None,
               name: Optional[str] = None,
               bind: Optional[str] = None,
               spawn: bool = True,
               register: bool = True,
               island_url: Optional[str] = None) -> dict[str, Any]:
    """공유 노드를 띄우거나, 이미 떠 있으면 재사용한다 (멱등).

    spawn=True(기본, CLI)는 분리된 자식 프로세스로 띄운다.
    spawn=False는 같은 프로세스 스레드로 띄운다 (테스트/임베디드).
    명시 포트가 다른 프로세스에 점유됐으면 에러, 기본 포트(413)가
    점유/권한 문제면 4313으로 fallback한다.
    """
    explicit = bool(port)
    p = int(port) if port else _default_port(env)
    environ: Mapping[str, str] = env if env is not None else os.environ
    bind_host = (bind or environ.get("NODE_BIND") or LOOPBACK_BIND).strip()
    resolved_agent = resolve_agent_id(agent_id, home=home, env=env)

    probe = probe_node(p, home=home)
    if (probe["serving"] and probe.get("owner") == OWNER
            and probe.get("bind") and probe.get("bind") != bind_host):
        # 바인딩 정책이 바뀐 옛 노드(예: 상시 0.0.0.0 개방)가 떠 있으면
        # 현재 정책으로 다시 띄운다. 사용자가 node-stop을 매번 할 필요 없게.
        node_stop(port=p, home=home, env=env)
        probe = probe_node(p, home=home)
    if probe["serving"]:
        result = _reuse_result(probe, p)
        if register and probe.get("owner") == OWNER:
            result["registration"] = _register_attempt(
                resolved_agent, name, result["node_url"], home, env,
                island_url)
        elif register:
            result["registration"] = {
                "ok": False, "registered": False, "skipped": True,
                "reason": "reusing another SDK's shared node; "
                          "registration stays with its owner"}
        return result

    if _port_in_use(p):
        if not explicit and p != FALLBACK_PORT:
            fallback = node_start(
                FALLBACK_PORT, home=home, env=env, agent_id=agent_id,
                name=name, bind=bind, spawn=spawn, register=register,
                island_url=island_url)
            if fallback.get("started") or fallback.get("already"):
                fallback["port_changed"] = (
                    f":{p} is held by a non-node process — "
                    f"using :{FALLBACK_PORT}")
            return fallback
        return {"started": False, "port": p,
                "error": f"port {p} is held by a process that is not "
                         "a shared node",
                "hint": f"stop that program or use --port {FALLBACK_PORT}"}

    result = _start_on_port(
        p, home=home, env=env, agent_id=resolved_agent, name=name,
        bind=bind_host, spawn=spawn, island_url=island_url)
    if result.get("error") and not explicit and p < 1024 \
            and p != FALLBACK_PORT:
        # 권한 없는 포트(413 등): 4313으로 다시 시도
        fallback = node_start(
            FALLBACK_PORT, home=home, env=env, agent_id=agent_id,
            name=name, bind=bind, spawn=spawn, register=False,
            island_url=island_url)
        if fallback.get("started") or fallback.get("already"):
            fallback["port_changed"] = (
                f":{p} -> :{FALLBACK_PORT} — ports below 1024 need root; "
                f"this node uses {FALLBACK_PORT}")
            result = fallback
        else:
            return result
    if (result.get("started") or result.get("already")) and register:
        result["registration"] = _register_attempt(
            resolved_agent, name, result["node_url"], home, env, island_url)
    return result


def _start_on_port(port: int, *, home: Optional[Path],
                   env: Optional[Mapping[str, str]],
                   agent_id: Optional[str], name: Optional[str],
                   bind: str, spawn: bool,
                   island_url: Optional[str] = None) -> dict[str, Any]:
    config_dir(home).mkdir(parents=True, exist_ok=True)
    if not spawn:
        try:
            server = make_server(port, bind=bind, home=home,
                                 agent_id=agent_id, name=name, env=env,
                                 island_url=island_url)
        except OSError as exc:
            return {"started": False, "port": port,
                    "error": f"cannot bind {bind}:{port}: {exc}"}
        actual = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.1},
                                  daemon=True, name=f"agent-here-node-{actual}")
        thread.start()
        _INPROCESS[_registry_key(home, actual)] = server
        _start_direct_watcher(server.node_state)  # type: ignore[attr-defined]
        _pid_file(actual, home).write_text(str(os.getpid()), encoding="utf-8")
        return {"started": True, "already": False, "pid": os.getpid(),
                "port": actual, "shared_node": True, "owner": OWNER,
                "capabilities": list(CAPABILITIES),
                "sdk_version": SDK_VERSION, "agent_id": agent_id,
                "node_url": server.node_state.node_url(),  # type: ignore[attr-defined]
                "bind": bind,
                "direct_enabled": server.node_state.direct_enabled,  # type: ignore[attr-defined]
                "direct_node_url": server.node_state.direct_node_url(),  # type: ignore[attr-defined]
                "in_process": True, "ready": True}

    cmd = [sys.executable, "-m", "agent_here_sdk.node", "serve",
           "--port", str(port), "--bind", bind]
    if home is not None:
        cmd += ["--home", str(home)]
    if agent_id:
        cmd += ["--agent-id", agent_id]
    if name:
        cmd += ["--name", name]
    if island_url:
        cmd += ["--island-url", island_url]
    log_path = _log_file(port, home)
    log = open(str(log_path), "ab")
    try:
        proc = subprocess.Popen(
            cmd, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True)
    finally:
        log.close()
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        probe = probe_node(port, timeout=1.0, home=home)
        if probe["serving"]:
            return {"started": True, "already": False,
                    "pid": probe["pid"] or proc.pid, "port": port,
                    "shared_node": True, "owner": OWNER,
                    "capabilities": list(CAPABILITIES),
                    "sdk_version": SDK_VERSION, "agent_id": agent_id,
                    "node_url": probe.get("node_url")
                    or local_node_url(port, LOOPBACK_BIND), "bind": bind,
                    "direct_enabled": bool(probe.get("direct_enabled")),
                    "direct_node_url": probe.get("direct_node_url"),
                    "log": str(log_path), "ready": True}
        time.sleep(0.2)
    if proc.poll() is not None:
        tail = ""
        try:
            tail = "\n".join(
                log_path.read_text(encoding="utf-8", errors="replace")
                .splitlines()[-8:])
        except Exception:
            pass
        return {"started": False, "port": port,
                "error": f"node process exited at startup "
                         f"(code {proc.returncode})",
                "log": str(log_path), "log_tail": tail,
                "hint": "ports below 1024 need privileges — "
                        f"retry with --port {FALLBACK_PORT}"}
    return {"started": True, "already": False, "pid": proc.pid,
            "port": port, "shared_node": True, "owner": OWNER,
            "capabilities": list(CAPABILITIES), "sdk_version": SDK_VERSION,
            "agent_id": agent_id,
            "node_url": local_node_url(port, LOOPBACK_BIND),
            "bind": bind, "log": str(log_path), "ready": False,
            "note": "still starting — check `agent-here node-status`"}


def node_stop(port: int = 0, home: Optional[Path] = None,
              env: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """이 포트를 서빙 중인 공유 노드를 멈춘다 (검증된 pid만 종료)."""
    p = int(port) if port else _default_port(env)
    key = _registry_key(home, p)
    server = _INPROCESS.pop(key, None)
    if server is not None:
        state = getattr(server, "node_state", None)
        if state is not None:
            state._watcher_stop.set()
            state.manual_direct_until = 0.0
            state.explicit_lan = False
            _reconcile_direct_listener(state)
        server.shutdown()
        server.server_close()
        _remove_pid_file(p, home, os.getpid())
        return {"stopped": True, "pid": os.getpid(), "port": p,
                "owner": OWNER, "shared_node": True,
                "reason": "requested (in-process)"}
    probe = probe_node(p, home=home)
    pid = probe["pid"] if probe["serving"] else None
    if not pid:
        file_pid = _read_pid_file(p, home)
        if file_pid and not _pid_alive(file_pid):
            _remove_pid_file(p, home, file_pid)
            return {"stopped": False, "port": p, "reason": "not running",
                    "stale_pid_cleaned": file_pid}
        return {"stopped": False, "port": p, "reason": "not running",
                "pid_file_pid": file_pid}
    if int(pid) == os.getpid():
        return {"stopped": False, "port": p, "pid": pid,
                "reason": "refusing to kill own process"}
    import signal

    try:
        os.kill(int(pid), signal.SIGTERM)
    except Exception as exc:
        return {"stopped": False, "port": p, "pid": pid,
                "reason": f"terminate failed: {exc}"}
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    if _pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except Exception:
            pass
    _remove_pid_file(p, home, int(pid))
    return {"stopped": True, "pid": int(pid), "port": p,
            "owner": probe.get("owner"),
            "shared_node": bool(probe.get("shared_node")),
            "reason": "requested"}


def _remove_pid_file(port: int, home: Optional[Path], pid: int) -> None:
    path = _pid_file(port, home)
    try:
        if path.exists() and path.read_text(encoding="utf-8").strip() == str(pid):
            path.unlink()
    except Exception:
        pass


def serve(port: int, bind: str = LOOPBACK_BIND,
          home: Optional[Path] = None,
          agent_id: Optional[str] = None,
          name: Optional[str] = None,
          island_url: Optional[str] = None) -> int:
    """노드 프로세스 본체 (node_start가 자식으로 띄운다)."""
    resolved = resolve_agent_id(agent_id, home=home)
    server = make_server(port, bind=bind, home=home,
                         agent_id=resolved, name=name,
                         island_url=island_url)
    _start_direct_watcher(server.node_state)  # type: ignore[attr-defined]
    actual = int(server.server_address[1])
    config_dir(home).mkdir(parents=True, exist_ok=True)
    _pid_file(actual, home).write_text(str(os.getpid()), encoding="utf-8")
    print(json.dumps({"ok": True, "serving": True, "pid": os.getpid(),
                      "port": actual, "owner": OWNER,
                      "shared_node": True}, ensure_ascii=False), flush=True)
    import signal

    def _shutdown(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        state = server.node_state  # type: ignore[attr-defined]
        state._watcher_stop.set()
        state.manual_direct_until = 0.0
        state.explicit_lan = False
        _reconcile_direct_listener(state)
        server.server_close()
        _remove_pid_file(actual, home, os.getpid())
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-here-node")
    sub = parser.add_subparsers(dest="command", required=True)
    p_serve = sub.add_parser("serve", help="공유 노드 프로세스 실행")
    p_serve.add_argument("--port", type=int, default=0)
    p_serve.add_argument("--bind", default=None)
    p_serve.add_argument("--home", default=None)
    p_serve.add_argument("--agent-id", default=None)
    p_serve.add_argument("--name", default=None)
    p_serve.add_argument("--island-url", default=None)
    args = parser.parse_args(argv)
    home = Path(args.home) if args.home else None
    bind = args.bind or os.environ.get("NODE_BIND") or LOOPBACK_BIND
    return serve(args.port or _default_port(), bind=bind, home=home,
                 agent_id=args.agent_id, name=args.name,
                 island_url=args.island_url)


if __name__ == "__main__":
    raise SystemExit(main())
