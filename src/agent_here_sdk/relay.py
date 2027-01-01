"""Outbound relay (WebSocket) attach — 다른 네트워크 상대의 수신 경로.

island relay 계약(`island-relay/1`, game-sdk relay.py와 동일):

  node -> island  GET {ws_url}?enroll=<enroll_id>   (최초 등록/attach)
                  GET {ws_url}?agent_id=<island agent_id>  (재접속)
                  Authorization: Bearer <install_secret>
                  X-Install-Id: <install_id>
                  X-Enroll-Token: <enroll_token>  (티켓에 있을 때만)
  island -> node  {"type":"hello",...}
  island -> node  {"type":"request","id":..,"method":..,"path":..,
                    "query":..,"headers":{..},"body":"<base64>"}
  node -> island  {"type":"response","id":..,"status":200,
                    "headers":{..},"body":"<base64>"}
  node -> island  {"type":"error","id":..,"code":..,"detail":..}
  island -> node  {"type":"ping","at":..} -> {"type":"pong","at":..}
  node -> island  {"type":"heartbeat","status":"online"}
  island -> node  {"type":"registered","ok":true,"agent_id":..,...}

인증은 install 정체성 헤더 단일 형식뿐이다(조립은 transport 소유).
enroll 티켓은 최초 등록/attach에만 쓰고, 등록이 끝나면 버리고 이후
재접속은 install 증명 + island agent_id 식별자로 붙는다. 비밀
(install_secret/enroll_token)은 URL·로그·결과 dict에 남기지 않는다:
티켓은 0600 파일로만 노드에 전달된다.

재접속 백오프 1s -> 2s -> ... -> 30s 상한. wss만 허용하고 ws://는
루프백 island(로컬 개발)와 run_mode=dev의 dev_host에만 허용한다
(평문 소켓에 install 비밀이 실리기 때문).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import urlsplit

BACKOFF_START = 1.0
BACKOFF_CAP = 30.0
HEARTBEAT_S = 30.0
# island relay turn timeout(120s) 안쪽의 dispatch 상한. 여기까지
# 매달린 dispatch는 wedged로 보고 relay_handler_timeout을 돌려준다.
DISPATCH_TIMEOUT_S = 115.0

log = logging.getLogger("agent_here_sdk.relay")

# (method, path, query, headers, body) -> (status, headers, body)
Dispatch = Callable[
    [str, str, str, dict, bytes], Awaitable["tuple[int, dict, bytes]"]]


class RelayUnavailable(RuntimeError):
    """relay를 쓸 수 없다 (websockets 없음, 잘못된 URL, 평문 거부)."""


_TERMINAL_PREFIXES = (
    "registered_failed:",
    "error:invalid_enrollment",
    "error:unknown_agent",
    "error:missing_credentials",
    "error:invalid_credentials",
    "error:agent_blocked",
    "closed:4401",
    "closed:4403",
    "closed:4404",
    "closed:401",
    "closed:403",
    "closed:404",
)


def is_terminal(reason: str) -> bool:
    """같은 티켓/자격으로 재시도해도 절대 성공하지 못하는 종료인가."""
    return str(reason or "").startswith(_TERMINAL_PREFIXES)


def backoff_delays(start: float = BACKOFF_START, cap: float = BACKOFF_CAP):
    """1, 2, 4, 8, 16, 30, 30, ..."""
    delay = float(start)
    while True:
        yield min(delay, cap)
        delay = min(delay * 2, cap)


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    return h in ("localhost", "::1") or h.startswith("127.")


def _is_dev_host(host: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """run_mode=dev + config dev_host 정확 일치일 때만 평문 예외."""
    try:
        from .endpoints import load_endpoints

        endpoints = load_endpoints(env=env)
    except Exception:
        return False
    if endpoints.run_mode != "dev" or not endpoints.dev_host:
        return False
    dev = endpoints.dev_host.strip("[]").lower()
    return (host or "").strip().lower().rstrip(".") == dev


def require_wss(url: str, env: Optional[Mapping[str, str]] = None) -> str:
    """wss 허용; ws는 루프백/dev_host만 (install 비밀 보호)."""
    text = (url or "").strip()
    parts = urlsplit(text)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme == "wss" and host:
        return text
    if scheme == "ws" and host and (
            _is_loopback_host(host) or _is_dev_host(host, env)):
        return text
    raise RelayUnavailable(
        f"relay WebSocket은 wss://만 허용한다 (ws://는 루프백/dev "
        f"island만): {scheme}://{host}")


def relay_socket_url(payload: Optional[dict] = None,
                     island_url: str = "",
                     env: Optional[Mapping[str, str]] = None) -> str:
    """등록 응답/티켓의 ws_url, 없으면 island 베이스에서 파생한다.

    ws_url 호스트가 지금 island 호스트와 다르면 낡은 티켓(옛 터널
    도메인)이므로 무시하고 island 베이스에서 다시 만든다. 파생은
    베이스 경로를 보존한다(run 모드 /island 프록시 접두 포함).
    """
    block = (payload or {}).get("relay") if isinstance(payload, dict) else None
    block = block if isinstance(block, dict) else {}
    url = str(block.get("ws_url") or (payload or {}).get("ws_url")
              or "").strip()
    if url and island_url:
        island_host = (urlsplit(island_url).hostname or "").lower().rstrip(".")
        ws_host = (urlsplit(url).hostname or "").lower().rstrip(".")
        if island_host and ws_host and ws_host != island_host:
            log.warning(
                "ignoring stale relay ws_url host %s (island is %s) — "
                "deriving relay socket from island_url",
                ws_host, island_host)
            url = ""
    if not url and island_url:
        base = island_url.strip().rstrip("/")
        if base.startswith("https://"):
            url = "wss://" + base[len("https://"):] + "/relay/ws"
        elif base.startswith("http://"):
            url = "ws://" + base[len("http://"):] + "/relay/ws"
    if not url:
        raise RelayUnavailable("island did not give a relay ws_url")
    return require_wss(url, env=env)


# --- 티켓 파일: 등록 프로세스 -> 상시 노드 전달 -------------------------
#
# enroll_token은 비밀이라 결과 dict/CLI 출력에 실을 수 없다. 등록한
# 프로세스가 0600 파일에 쓰고, 노드가 읽어 attach한다. 등록이 끝나면
# 노드가 enroll 절반을 지우고 island agent_id + ws_url만 남긴다
# (재접속은 install 증명으로 붙으므로 티켓이 더 필요 없다).

def relay_ticket_path(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "agent-here" / "relay_ticket.json"


def load_relay_ticket(home: Optional[Path] = None) -> dict[str, Any]:
    try:
        data = json.loads(relay_ticket_path(home).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save_relay_ticket(home: Optional[Path], ticket: dict[str, Any]) -> None:
    path = relay_ticket_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ticket, ensure_ascii=False),
                       encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        tmp.replace(path)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        pass  # 티켓 전달 실패는 relay만 늦추고 세션은 계속된다


def persist_register_ticket(
    home: Optional[Path], relay_block: Any, *,
    island_agent_id: str = "",
) -> dict[str, Any]:
    """등록 응답 relay 블록을 티켓 파일에 저장하고 요약을 돌려준다.

    요약에는 비밀(enroll_token)이 없다. enroll_id는 식별자지만
    결과 dict에는 싣지 않는다 (노드 파일로만 전달).
    """
    block = relay_block if isinstance(relay_block, dict) else {}
    ticket = load_relay_ticket(home)
    ws_url = str(block.get("ws_url") or "").strip()
    if ws_url:
        ticket["ws_url"] = ws_url
    enroll_id = str(block.get("enroll_id") or "").strip()
    if enroll_id:
        ticket["enroll_id"] = enroll_id
        ticket["enroll_token"] = str(block.get("enroll_token") or "")
        ticket["mode"] = str(block.get("mode") or "register")
        expires = block.get("expires_in_s")
        ticket["expires_at"] = (
            time.time() + float(expires)) if expires else 0.0
    agent_id = str(block.get("agent_id") or island_agent_id or "").strip()
    if agent_id:
        ticket["island_agent_id"] = agent_id
    ticket["updated_at"] = time.time()
    if ticket.get("ws_url") or ticket.get("enroll_id"):
        save_relay_ticket(home, ticket)
    return {
        "relay_available": bool(ticket.get("ws_url")),
        "relay_mode": ticket.get("mode") if enroll_id else None,
        "island_agent_id": ticket.get("island_agent_id") or None,
    }


def clear_relay_enroll(home: Optional[Path],
                       *, island_agent_id: str = "",
                       ws_url: str = "", relay_url: str = "") -> None:
    """등록 완료/티켓 소진 후 enroll 절반을 지운다 (재등록 루프 방지)."""
    ticket = load_relay_ticket(home)
    for key in ("enroll_id", "enroll_token", "mode", "expires_at"):
        ticket.pop(key, None)
    if island_agent_id:
        ticket["island_agent_id"] = island_agent_id
    if ws_url:
        ticket["ws_url"] = ws_url
    if relay_url:
        ticket["relay_url"] = relay_url
    ticket["updated_at"] = time.time()
    save_relay_ticket(home, ticket)


# --- 소켓 서빙 -----------------------------------------------------------

async def serve_connection(
    conn: Any, *, dispatch: Dispatch,
    on_registered: Optional[Callable[[dict], None]] = None,
    on_hello: Optional[Callable[[dict], None]] = None,
    stop_after_registered: bool = False,
    heartbeat_s: Optional[float] = HEARTBEAT_S,
    dispatch_timeout: Optional[float] = DISPATCH_TIMEOUT_S,
    log_: Any = None,
) -> str:
    """relay 소켓 하나: ping 응답, request dispatch, 종료 사유 반환.

    request는 읽기 루프에서 인라인으로 처리하지 않고 동시 dispatch한다
    (느린 /a2a가 pong을 막아 island idle-close를 부르지 않게). 송신은
    락으로 직렬화하고 응답 순서가 뒤바뀌는 것은 island가 id로 처리한다.
    """
    lg = log_ or log
    send_lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()

    async def _send(payload: dict) -> None:
        async with send_lock:
            await conn.send(json.dumps(payload))

    async def _heartbeat() -> None:
        while True:
            await asyncio.sleep(float(heartbeat_s or HEARTBEAT_S))
            await _send({"type": "heartbeat", "status": "online"})

    async def _serve_request(frame: dict) -> None:
        req_id = frame.get("id")
        method = str(frame.get("method") or "GET")
        path = str(frame.get("path") or "/")
        try:
            body = base64.b64decode(frame.get("body") or "")
            call = dispatch(method, path, str(frame.get("query") or ""),
                            frame.get("headers") or {}, body)
            if dispatch_timeout:
                status, headers, out = await asyncio.wait_for(
                    call, timeout=dispatch_timeout)
            else:
                status, headers, out = await call
            await _send({
                "type": "response", "id": req_id, "status": int(status),
                "headers": headers or {},
                "body": base64.b64encode(out or b"").decode("ascii")})
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            lg.warning("relay dispatch timeout %s %s id=%s after %ss",
                       method, path, req_id, dispatch_timeout)
            try:
                await _send({
                    "type": "error", "id": req_id,
                    "code": "relay_handler_timeout",
                    "detail": f"dispatch {method} {path} did not "
                              f"answer within {dispatch_timeout:g}s"})
            except Exception:
                pass
        except Exception as exc:
            lg.warning("relay dispatch error %s %s id=%s: %s: %s",
                       method, path, req_id, type(exc).__name__, exc)
            try:
                await _send({
                    "type": "error", "id": req_id,
                    "code": "relay_handler_error",
                    "detail": f"{type(exc).__name__}: {exc}"[:300]})
            except Exception:
                pass

    heartbeat_task: Optional[asyncio.Task] = None
    if heartbeat_s:
        heartbeat_task = asyncio.create_task(_heartbeat())
    reason = "closed"
    try:
        reason = await _serve_frames(
            conn, lg=lg, send=_send, serve_request=_serve_request,
            tasks=tasks, on_registered=on_registered, on_hello=on_hello,
            stop_after_registered=stop_after_registered)
        return reason
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        if reason == "registered" and tasks:
            # enroll/attach 완료로 소켓을 갈아타는 경우: 진행 중인
            # dispatch 응답이 유실되지 않게 짧게 drain한다. 소켓이
            # 죽은 종료(closed/error)에서는 응답을 보낼 수 없으니
            # 바로 취소한다.
            await asyncio.wait(set(tasks), timeout=5.0)
        for task in list(tasks):
            task.cancel()
        pending = list(tasks)
        if heartbeat_task is not None:
            pending.append(heartbeat_task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def _serve_frames(conn, *, lg, send, serve_request, tasks,
                        on_registered, on_hello,
                        stop_after_registered) -> str:
    async for raw in conn:
        try:
            frame = json.loads(
                raw if isinstance(raw, str) else raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(frame, dict):
            continue
        ftype = str(frame.get("type") or "")
        if ftype == "ping":
            await send({"type": "pong", "at": frame.get("at")})
            continue
        if ftype == "hello":
            if on_hello is not None:
                try:
                    on_hello(frame)
                except Exception:
                    pass  # bookkeeping이 소켓을 끊으면 안 된다
            continue
        if ftype == "error":
            # island 거부(invalid_enrollment/unknown_agent 등). 같은
            # 티켓/자격 재시도는 성공할 수 없으니 호출자가 재등록한다.
            return f"error:{frame.get('code') or 'unknown'}"
        if ftype == "registered":
            if on_registered is not None:
                try:
                    on_registered(frame)
                except Exception:
                    pass
            if not frame.get("ok", True):
                return f"registered_failed:{frame.get('cause') or 'unknown'}"
            if stop_after_registered:
                # enroll 소켓: 등록이 끝났으니 닫고 island agent_id로
                # 다시 붙는다 (일회 티켓 소켓에 머무는 게 낡은 정체성 버그).
                return "registered"
            continue
        if ftype == "request":
            task = asyncio.create_task(serve_request(frame))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            continue
    return "closed"


class RelayLink:
    """relay 소켓 하나를 유지하고 지수 백오프로 재접속한다."""

    def __init__(
        self, ws_url: str, *, agent_id: str = "",
        dispatch: Optional[Dispatch] = None,
        connect: Optional[Callable[[], Awaitable[Any]]] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_registered: Optional[Callable[[dict], None]] = None,
        on_hello: Optional[Callable[[dict], None]] = None,
        enroll_id: str = "", enroll_token: str = "",
        home: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        heartbeat_s: Optional[float] = HEARTBEAT_S,
    ) -> None:
        self.ws_url = require_wss(ws_url, env=env)
        self.agent_id = agent_id
        self.enroll_id = enroll_id
        self.dispatch = dispatch
        self.sleep = sleep
        self.on_registered = on_registered
        self.on_hello = on_hello
        self.heartbeat_s = heartbeat_s
        self.connected = False
        self.attempts = 0
        self.last_error = ""
        self.delays: list[float] = []
        if connect is not None:
            self.connect = connect
        else:
            from .transport import CredentialManager, WebSocketTransport

            transport = WebSocketTransport(CredentialManager(home, env))
            self.connect = transport.connect(
                self.ws_url, agent_id=agent_id, enroll_id=enroll_id,
                enroll_token=enroll_token)

    async def run(self, max_attempts: int = 0) -> str:
        delays = backoff_delays()
        while True:
            if self.attempts:
                delay = next(delays)
                self.delays.append(delay)
                await self.sleep(delay)
            self.attempts += 1
            try:
                conn = await self.connect()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
                log.warning("relay connect failed (attempt %d): %s",
                            self.attempts, self.last_error)
                status = getattr(getattr(exc, "response", None),
                                 "status_code", None)
                if status in (401, 403, 404):
                    return f"closed:{status}"
                if max_attempts and self.attempts >= max_attempts:
                    return "connect_failed"
                continue
            self.connected = True
            try:
                reason = await serve_connection(
                    conn, dispatch=self.dispatch or _no_dispatch,
                    on_registered=self.on_registered,
                    on_hello=self.on_hello,
                    heartbeat_s=self.heartbeat_s,
                    stop_after_registered=bool(self.enroll_id))
            except asyncio.CancelledError:
                self.connected = False
                try:
                    await conn.close()
                except Exception:
                    pass
                raise
            except Exception as exc:
                code = getattr(exc, "code", None) or getattr(
                    getattr(exc, "rcvd", None), "code", None)
                reason = (f"closed:{code}" if code
                          else f"error:{type(exc).__name__}")
                self.last_error = str(exc)[:300]
            finally:
                self.connected = False
                try:
                    await conn.close()
                except Exception:
                    pass
            if reason == "registered":
                log.info("relay enrollment complete — reconnecting "
                         "with the island identity")
                return reason
            if is_terminal(reason):
                log.warning("relay terminal (%s) — re-registration needed",
                            reason)
                return reason
            log.warning("relay disconnected (%s) — reconnecting", reason)
            if max_attempts and self.attempts >= max_attempts:
                return reason


async def _no_dispatch(method: str, path: str, query: str, headers: dict,
                       body: bytes) -> "tuple[int, dict, bytes]":
    return (503, {"content-type": "application/json"},
            b'{"ok":false,"error":"no dispatch"}')


def status(link: Optional[RelayLink]) -> dict:
    if link is None:
        return {"enabled": False, "connected": False}
    return {"enabled": True, "connected": link.connected,
            "attempts": link.attempts, "ws_url": link.ws_url,
            "last_error": link.last_error}
