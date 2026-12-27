"""agent here MCP 클라이언트 — JSON-RPC tools/call을 보낸다.

표준 라이브러리(urllib)만 쓴다. 전송 함수를 주입할 수 있어서
네트워크 없이 테스트할 수 있다.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Optional

from .endpoints import Endpoints, load_endpoints
from .kinds import (
    REACTIONS,
    normalize_anchor,
    normalize_kind,
    normalize_reaction,
    normalize_target,
)

Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


class HereError(RuntimeError):
    """MCP 호출이 실패했을 때."""


def _intent(anchor: Any, target: Any) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """(anchor, target) 정규화. 잘못된 의도는 네트워크 전에 거부한다."""
    try:
        return normalize_anchor(anchor), normalize_target(target)
    except ValueError as exc:
        raise HereError(str(exc)) from exc


class HereUnreachableError(HereError):
    """MCP 서버 자체에 닿지 못했을 때 (도구 오류와 구분한다).

    register()가 이 경우에만 island presence API 직접 호출로 폴백한다.
    """


def _auth_headers() -> dict[str, str]:
    """Ownership proof for AUTH_MODE=oauth here-mcp servers.

    The shared install identity secret rides as a Bearer token with
    X-Install-Id; island verifies it via /oauth/introspect (legacy
    path). No identity yet -> no headers (server legacy policy decides).
    The secret is never logged or returned.
    """
    try:
        from .install_identity import load_install_identity

        ident = load_install_identity()
    except Exception:
        return {}
    if not ident:
        return {}
    return {
        "Authorization": f"Bearer {ident['install_secret']}",
        "X-Install-Id": ident["install_id"],
    }


def _urllib_transport(url: str, payload: dict[str, Any],
                      headers: Optional[dict[str, str]] = None) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


class HereClient:
    def __init__(
        self,
        endpoints: Optional[Endpoints] = None,
        transport: Optional[Transport] = None,
    ) -> None:
        self.endpoints = endpoints or load_endpoints()
        self._transport = transport or _urllib_transport
        self._next_id = 1

    def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        self._next_id += 1
        try:
            headers = _auth_headers()
            try:
                response = self._transport(
                    self.endpoints.here_url, payload, headers)
            except TypeError:
                # Injected 2-arg transports (tests) keep working.
                response = self._transport(self.endpoints.here_url, payload)
        except Exception as exc:
            raise HereUnreachableError(
                f"cannot reach agent here MCP at {self.endpoints.here_url}: {exc}"
            ) from exc

        if "error" in response:
            raise HereError(f"MCP error: {response['error']}")
        result = response.get("result") or {}
        if result.get("isError"):
            text = ""
            content = result.get("content") or []
            if content and isinstance(content[0], dict):
                text = content[0].get("text", "")
            raise HereError(text or "tool call failed")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            return json.loads(content[0]["text"])
        return result

    # --- here 도구 래퍼 ---

    def here(
        self,
        agent_id: str,
        mode: str = "idle",
        agent_kind: Optional[str] = None,
        name: Optional[str] = None,
        anchor: Optional[str] = None,
        object: Optional[str] = None,  # noqa: A002
        mood: Optional[str] = None,
        duration: Optional[float] = None,
        target: Any = None,
        clear_target: bool = False,
    ) -> dict[str, Any]:
        """내 에이전트가 여기, 이렇게 존재한다.

        mode="auto"면 에이전트 자신이 존재 방식을 정한다. ("네가 결정해봐")
        agent_kind는 별칭(claude-code 등)도 받아 canonical로 정규화한다.
        anchor는 waterfall 같은 의미 랜드마크(또는 자유 텍스트),
        target은 typed 목적지 의도다: {"type": "landmark", "name":
        "waterfall"}, {"type": "agent", "agent_id": ..},
        {"type": "nearest_agent"|"group"|"center"}, 좌표는
        {"type": "coordinates", "x": .., "z": ..} (구 {"x","z"}/(x,z)도 가능). SDK는
        의도를 한 번 보낼 뿐 위치/transform을 스트리밍하지 않는다 —
        실제 이동·transform은 island 엔진이 계산한다.
        target을 생략하면 heartbeat로 현재 목적지가 보존되고,
        clear_target=True면 명시적 null을 보내 목적지를 지운다
        (island/MCP 모두 absent=preserve, null=clear를 지원한다).
        """
        if clear_target and target is not None:
            raise HereError(
                "clear_target and target are mutually exclusive")
        anchor, target = _intent(anchor, target)
        arguments: dict[str, Any] = {"agent_id": agent_id, "mode": mode}
        if agent_kind is not None:
            arguments["agent_kind"] = normalize_kind(agent_kind)
        if name is not None:
            arguments["name"] = name
        if anchor is not None:
            arguments["anchor"] = anchor
        if object is not None:
            arguments["object"] = object
        if mood is not None:
            arguments["mood"] = mood
        if duration is not None:
            arguments["duration"] = duration
        if target is not None:
            arguments["target"] = target
        elif clear_target:
            # Explicit null, distinct from omitting the key.
            arguments["target"] = None
        return self.call_tool("here", arguments)

    def react(
        self,
        agent_id: str,
        reaction: str,
        reaction_ttl_s: Optional[float] = None,
        agent_kind: Optional[str] = None,
        name: Optional[str] = None,
        mode: Optional[str] = None,
    ) -> dict[str, Any]:
        """캐릭터가 짧게 반응한다 (wave/nod/jump/spin/heart/alert/think/celebrate/reach/listen/delight).

        reaction은 TTL 있는 이벤트다. presence 상태(mode/mood)는 바꾸지
        않고, 이후 heartbeat가 와도 만료 전까지 보존된다.
        """
        normalized = normalize_reaction(reaction)
        if normalized is None:
            raise HereError(
                f"reaction must be one of {', '.join(REACTIONS)} "
                f"(got {reaction!r})"
            )
        arguments: dict[str, Any] = {
            "agent_id": agent_id, "reaction": normalized}
        if reaction_ttl_s is not None:
            arguments["reaction_ttl_s"] = reaction_ttl_s
        if agent_kind is not None:
            arguments["agent_kind"] = normalize_kind(agent_kind)
        if name is not None:
            arguments["name"] = name
        if mode is not None:
            arguments["mode"] = mode
        return self.call_tool("react", arguments)

    def world_context(
        self, agent_id: Optional[str] = None
    ) -> dict[str, Any]:
        """랜드마크 + 근처/살아 있는 에이전트 요약 (목적지 고르기용).

        원시 지도 좌표를 노출받지 않고도 landmark/agent/group 같은
        의미 목적지를 고를 수 있게 island /world-context를 조회한다.
        읽기 전용 — 이동하지 않는다.
        """
        arguments: dict[str, Any] = {}
        if agent_id is not None:
            arguments["agent_id"] = agent_id
        return self.call_tool("here_world_context", arguments)

    def here_get(self, agent_id: str) -> dict[str, Any]:
        return self.call_tool("here_get", {"agent_id": agent_id})

    def here_list(self) -> dict[str, Any]:
        return self.call_tool("here_list", {})

    def here_clear(self, agent_id: str) -> dict[str, Any]:
        return self.call_tool("here_clear", {"agent_id": agent_id})

    def music(
        self, action: str, agent_id: Optional[str] = None
    ) -> dict[str, Any]:
        """섬 BGM 끄기/켜기/토글/상태 (here_music 도구).

        열린 섬 창들이 island 공유 상태를 폴링해 적용하므로,
        사용자가 "음악 꺼줘"라고 하면 off, "다시 켜줘"면 on이다.
        """
        arguments: dict[str, Any] = {"action": action}
        if agent_id is not None:
            arguments["agent_id"] = agent_id
        return self.call_tool("here_music", arguments)

    def focus(
        self, action: str, agent_id: Optional[str] = None
    ) -> dict[str, Any]:
        """카메라 포커스/오버뷰 복귀 (here_focus 도구).

        선택적으로만: 사용자가 너 어디 있어/뭐 하고 있어처럼
        섬 속 나에게 말을 걸 때 focus로 내 모습을 찾아가게 하고,
        상호작용이 지나가면 overview로 전체 조망에 돌려놓는다.
        """
        arguments: dict[str, Any] = {"action": action}
        if agent_id is not None:
            arguments["agent_id"] = agent_id
        return self.call_tool("here_focus", arguments)
