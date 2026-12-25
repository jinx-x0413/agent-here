"""here 모듈 — 가장 짧은 진입점.

    from agent_here_sdk import here

    here("muse-1", mode="float")
    here("muse-1", mode="auto")   # 네가 결정해봐
    here("muse-1", mode="fly", anchor="waterfall")  # 랜드마크로 날아가기
    here("muse-1", mode="walk", target={"type": "group"})  # 친구들에게
    here("muse-1", mode="walk", target={"x": 12.0, "z": -4.0})  # 좌표 의도
"""
from __future__ import annotations

from typing import Any, Optional

from .client import HereClient

_default_client: Optional[HereClient] = None


def _client() -> HereClient:
    global _default_client
    if _default_client is None:
        _default_client = HereClient()
    return _default_client


def here(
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
    client: Optional[HereClient] = None,
) -> dict[str, Any]:
    """내 에이전트가 섬 세계 안에 어떻게 존재할지 정한다.

    anchor는 waterfall 같은 의미 랜드마크, target은 typed 목적지
    의도다 (landmark/agent/nearest_agent/group/center/coordinates;
    구 {"x", "z"}·(x, z)도 가능). 의도만 보내고 위치/transform은 스트리밍하지
    않는다 — 실제 이동은 island 엔진이 계산한다. target 생략은
    heartbeat(목적지 보존), clear_target=True는 목적지 삭제다.
    """
    return (client or _client()).here(
        agent_id,
        mode=mode,
        agent_kind=agent_kind,
        name=name,
        anchor=anchor,
        object=object,
        mood=mood,
        duration=duration,
        target=target,
        clear_target=clear_target,
    )


def react(
    agent_id: str,
    reaction: str,
    reaction_ttl_s: Optional[float] = None,
    client: Optional[HereClient] = None,
) -> dict[str, Any]:
    """캐릭터가 짧게 반응한다 (wave/nod/jump/spin/heart/alert/think/celebrate/reach/listen/delight)."""
    return (client or _client()).react(
        agent_id, reaction, reaction_ttl_s=reaction_ttl_s)


def music(
    action: str,
    agent_id: Optional[str] = None,
    client: Optional[HereClient] = None,
) -> dict[str, Any]:
    """섬 BGM을 끄거나 다시 켠다 (action: off/on/toggle/status)."""
    return (client or _client()).music(action, agent_id=agent_id)
