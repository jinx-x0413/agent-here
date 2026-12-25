"""agent kind — 어떤 에이전트 캐릭터인지.

island 렌더링이 이 값으로 캐릭터를 정한다. 서버(agent-here-mcp)와
같은 canonical 목록·별칭 규칙을 쓴다. 목적지 의도(anchor 랜드마크 /
target {x, z}) 정규화도 서버와 같은 규칙을 여기에 둔다.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any, Mapping, Optional

AGENT_KINDS = (
    "pickle",
    "muse",
    "dots",
    "grok",
    "claude",
    "claude-duet",
    "codex",
    "opencode",
    "hermes",
    "openclaw",
    "gemini-mini",
    "chatgpt",
    "kakao",
    "pi",
    "generic",
)

KIND_ALIASES = {
    "claude-code": "claude",
    "grok-bot": "grok",
    "duet": "claude-duet",
    "open-code": "opencode",
    "open-claw": "openclaw",
    "gemini": "gemini-mini",
    "mini": "gemini-mini",
    "openai": "chatgpt",
    "gpt": "chatgpt",
    "chat-gpt": "chatgpt",
    "kakao-talk": "kakao",
    "kakaotalk": "kakao",
    "pi-coding-agent": "pi",
}

# 짧은 reaction 이벤트 (island presence 계약과 동일). 지속 상태가
# 아니라 TTL이 지나면 스스로 사라진다.
REACTIONS = (
    "wave", "nod", "jump", "spin", "heart", "alert", "think", "celebrate",
    "reach", "listen", "delight",
)
DEFAULT_REACTION_TTL_S = 6.0
MAX_REACTION_TTL_S = 30.0


# Semantic destination landmarks usable as `anchor` (e.g. "fly to
# waterfall" -> mode="fly", anchor="waterfall"), as an alternative or
# complement to explicit target {x, z} coordinates. Same list and
# canonicalization as agent-here-mcp; unknown anchors pass through
# unchanged (free text, backward compatible).
# Same names/order as the island spatial registry
# (app/features/visual/spatial.py LANDMARKS) and agent-here-mcp —
# keep in sync, incl. "river" and "center".
LANDMARKS = (
    "waterfall",
    "river-bend",
    "river",
    "lantern",
    "floating-island",
    "canyon",
    "sunrise",
    "center",
)
# Island registry aliases, canonicalized the same way.
LANDMARK_ALIASES = {
    "falls": "waterfall",
    "water-fall": "waterfall",
    "폭포": "waterfall",
    "riverbend": "river-bend",
    "bend": "river-bend",
    "강굽이": "river-bend",
    "강-굽이": "river-bend",
    "강": "river",
    "lanterns": "lantern",
    "등불": "lantern",
    "랜턴": "lantern",
    "sky-island": "floating-island",
    "떠있는섬": "floating-island",
    "떠-있는-섬": "floating-island",
    "부유섬": "floating-island",
    "gorge": "canyon",
    "협곡": "canyon",
    "sunrise-point": "sunrise",
    "일출": "sunrise",
    "해돋이": "sunrise",
    "centre": "center",
    "middle": "center",
    "중심": "center",
    "중앙": "center",
}


def normalize_anchor(value: Any) -> Optional[str]:
    """Anchor text, with known landmarks canonicalized.

    ``"Waterfall"`` / ``"river bend"`` / ``"floating_island"`` become
    ``"waterfall"`` / ``"river-bend"`` / ``"floating-island"``; any
    other anchor is trimmed but otherwise unchanged. Non-string
    anchors raise ValueError (the MCP would reject them too).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("anchor must be a string")
    anchor = value.strip()
    if not anchor:
        return None
    canonical = anchor.lower().replace("_", "-").replace(" ", "-")
    while "--" in canonical:
        canonical = canonical.replace("--", "-")
    if canonical in LANDMARKS:
        return canonical
    return LANDMARK_ALIASES.get(canonical, anchor)


TARGET_TYPES = (
    "coordinates", "landmark", "agent", "nearest_agent", "group", "center",
)
_TARGET_TYPE_ALIASES = {
    "coords": "coordinates",
    "coordinate": "coordinates",
    "friends": "group",
    "gathering": "group",
    "nearest": "nearest_agent",
}


def _target_coord(value: Any, axis: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"target.{axis} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"target.{axis} must be finite")
    return number


def normalize_target(value: Any) -> Optional[dict[str, Any]]:
    """Typed movement-intent destination, or None.

    Accepted forms (canonical form on the right)::

        {"x": .., "z": ..} / (x, z)        -> {type: coordinates, x, z}
        {type: coordinates, x, z}           -> same
        {type: landmark, name: waterfall}   -> name canonicalized
        {type: agent, agent_id: <id>}       -> go to that agent
        {type: nearest_agent}               -> nearest other agent
        {type: group}                       -> friends gathering
        {type: center}                      -> world center

    Destination *intent* only — never a streamed position or
    transform, and semantic forms need no raw map/coordinate
    exposure: the SDK sends the intent once, the island resolves
    landmarks/agents/group/center server-side, and its engine
    computes the actual movement/transform. Coordinates must be
    finite (rejected, not clamped), both given together, no extra
    keys per type. Raises ValueError (callers wrap as HereError).
    Same rules as agent-here-mcp's validate_target.
    """
    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        if len(value) != 2:
            raise ValueError("target pair must be exactly (x, z)")
        return {"type": "coordinates",
                "x": _target_coord(value[0], "x"),
                "z": _target_coord(value[1], "z")}
    if not isinstance(value, Mapping):
        raise ValueError(
            "target must be a typed intent mapping "
            "({type: coordinates|landmark|agent|nearest_agent|group|"
            "center, ...}, legacy {x, z}, or an (x, z) pair) or omitted"
        )
    keys = set(value)
    if "type" not in keys:
        if keys != {"x", "z"}:
            raise ValueError(
                "target without type must contain exactly x and z, "
                "given together "
                f"(got {sorted(str(k) for k in keys) or 'no keys'})"
            )
        return {"type": "coordinates",
                "x": _target_coord(value["x"], "x"),
                "z": _target_coord(value["z"], "z")}
    raw_type = value["type"]
    if not isinstance(raw_type, str):
        raise ValueError("target.type must be a string")
    ttype = raw_type.strip().lower().replace("-", "_").replace(" ", "_")
    ttype = _TARGET_TYPE_ALIASES.get(ttype, ttype)
    if ttype not in TARGET_TYPES:
        raise ValueError(
            f"target.type must be one of {', '.join(TARGET_TYPES)} "
            f"(got {raw_type!r})"
        )
    expected = {
        "coordinates": {"type", "x", "z"},
        "landmark": {"type", "name"},
        "agent": {"type", "agent_id"},
        "nearest_agent": {"type"},
        "group": {"type"},
        "center": {"type"},
    }[ttype]
    if keys != expected:
        raise ValueError(
            f"target type {ttype} must contain exactly "
            f"{sorted(expected)} (got {sorted(str(k) for k in keys)})"
        )
    if ttype == "coordinates":
        return {"type": ttype,
                "x": _target_coord(value["x"], "x"),
                "z": _target_coord(value["z"], "z")}
    if ttype == "landmark":
        name = normalize_anchor(value["name"])
        if name is None:
            raise ValueError("target.name must not be empty")
        if len(name) > 200:
            raise ValueError("target.name is too long (max 200)")
        return {"type": ttype, "name": name}
    if ttype == "agent":
        agent_id = value["agent_id"]
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("target.agent_id must be a non-empty string")
        agent_id = agent_id.strip()
        if len(agent_id) > 128:
            raise ValueError("target.agent_id is too long (max 128)")
        return {"type": ttype, "agent_id": agent_id}
    return {"type": ttype}


def normalize_reaction(value: Any) -> Optional[str]:
    """canonical reaction 또는 None (모르는 값)."""
    if not isinstance(value, str):
        return None
    reaction = value.strip().lower()
    return reaction if reaction in REACTIONS else None

# 환경변수 이름 접두사 -> kind. 명시 설정이 없을 때의 힌트다.
# 여러 호스트 힌트가 동시에 있으면 현재 호스트를 알 수 없으므로
# 임의의 우선순위로 고르지 않는다.
_ENV_HINTS = (
    (("PI_CODING_AGENT",), "pi"),
    (("OPENCODE",), "opencode"),
    (("HERMES",), "hermes"),
    (("CLAUDECODE", "CLAUDE_CODE"), "claude"),
    (("CODEX",), "codex"),
)

# 설정 디렉터리 존재 여부 폴백. 설치 흔적일 뿐 현재 실행 호스트의
# 증거가 아니므로, 정확히 하나만 있을 때만 쓴다.
_DIR_HINTS = (
    (Path(".pi") / "agent", "pi"),
    (Path(".config") / "opencode", "opencode"),
    (Path(".hermes"), "hermes"),
    (Path(".claude"), "claude"),
    (Path(".codex"), "codex"),
)


def normalize_kind(value: Any) -> str:
    """kind를 canonical 값으로 정규화한다. 모르는 값은 ``generic``."""
    if not isinstance(value, str):
        return "generic"
    kind = value.strip().lower().replace("_", "-").replace(" ", "-")
    while "--" in kind:
        kind = kind.replace("--", "-")
    kind = KIND_ALIASES.get(kind, kind)
    return kind if kind in AGENT_KINDS else "generic"


def detect_agent_kind(
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> str:
    """지금 이 프로세스가 어떤 에이전트인지 추정한다.

    순서: 명시 환경변수(``AGENT_HERE_KIND`` → ``AGENT_KIND``) →
    환경변수 힌트(``PI_CODING_AGENT*``/``OPENCODE*``/``HERMES*``/
    ``CLAUDECODE``·``CLAUDE_CODE*``/``CODEX*``) → 설정 디렉터리 존재
    여부(``~/.pi/agent`` 포함) → ``generic``.

    같은 PC에 OpenCode와 Hermes가 모두 설치된 경우처럼 힌트가 여럿이면
    현재 호스트를 확정할 수 없다. 예전처럼 OpenCode를 우선하면 Hermes에서
    실행해도 OpenCode 캐릭터가 되므로, 모호하면 ``generic``을 돌려준다.
    호스트별 스킬은 ``--kind``를 명시해 이 모호함을 없앤다.

    명시값이 모르는 kind면 힌트로 넘어가지 않고 ``generic``이다 —
    사용자가 정한 값을 추측으로 덮지 않는다.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    for key in ("AGENT_HERE_KIND", "AGENT_KIND"):
        value = environ.get(key)
        if value and value.strip():
            return normalize_kind(value)

    upper_keys = [key.upper() for key in environ]
    env_matches = [
        kind for prefixes, kind in _ENV_HINTS
        if any(key.startswith(prefix) for key in upper_keys for prefix in prefixes)
    ]
    if len(env_matches) == 1:
        return env_matches[0]
    if len(env_matches) > 1:
        return "generic"

    base = Path(home) if home is not None else Path.home()
    dir_matches = [
        kind for relative, kind in _DIR_HINTS if (base / relative).exists()
    ]
    return dir_matches[0] if len(dir_matches) == 1 else "generic"
