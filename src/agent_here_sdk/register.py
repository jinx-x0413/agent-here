"""register — 내 에이전트를 섬 세계에 등록한다.

agent_id 결정 순서:
  1. 명시적으로 준 agent_id
  2. 공유 설치 정체성 재사용/생성
     (``~/.config/agent-game-sdk/agent/install_identity.json``의 install_id;
     agent-game이 먼저 만들었으면 재사용하고, 없으면 agent-here가 만들어
     나중에 설치되는 agent-game도 같은 정체성을 재사용한다)
  3. 이전에 저장한 ``~/.config/agent-here/agent.json``의 사용자 지정 agent_id

결정한 {agent_id, agent_kind, name}은 ``~/.config/agent-here/agent.json``에
저장해서 다음 실행에서도 같은 캐릭터로 존재한다. 설치 비밀은 공유
정체성 파일에만 있고 agent.json·결과·로그에는 복사하지 않는다.

전송은 agent-here-mcp의 ``here`` 도구가 1순위다. MCP에 닿지 않으면
island presence API(run: ``POST {origin}/island/presence`` 프록시 경로,
dev: ``POST http://<dev_host>:8001/presence`` 직접)로 보내고 ``via``에
``"island-direct"``라고 표시한다.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from .client import HereClient, HereError, HereUnreachableError
from .endpoints import Endpoints
from .install_identity import (
    InstallIdentityError,
    ensure_install_identity,
    load_install_identity,
)
from .transport import install_auth_headers
from .kinds import (
    LANDMARKS,
    REACTIONS,
    detect_agent_kind,
    normalize_anchor,
    normalize_kind,
    normalize_reaction,
    normalize_target,
)

Opener = Callable[..., Any]

_INTERNAL_NAME_RE = re.compile(
    r"^(?:inst_[0-9a-f]{16,}|agent_[0-9a-f]{12,}|"
    r"agent-here-[0-9a-f]{12,})$",
    re.IGNORECASE,
)


def clean_display_name(value: Any, agent_id: Optional[str] = None) -> Optional[str]:
    """Registered display name only; internal ids are never a name."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or _INTERNAL_NAME_RE.fullmatch(name):
        return None
    if agent_id and name == agent_id.strip():
        return None
    return name


def _resolved_display_name(
    explicit: Optional[str], persisted: Mapping[str, Any],
    agent_id: Optional[str] = None,
) -> Optional[str]:
    if explicit is not None:
        name = clean_display_name(explicit, agent_id)
        if name is None:
            raise HereError(
                "name must be a registered display name, not an internal id")
        return name
    return clean_display_name(persisted.get("name"), agent_id)


def _home(home: Optional[Path]) -> Path:
    return Path(home) if home is not None else Path.home()


def identity_path(home: Optional[Path] = None) -> Path:
    return _home(home) / ".config" / "agent-here" / "agent.json"


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_persisted_identity(home: Optional[Path] = None) -> dict[str, Any]:
    return _read_json(identity_path(home)) or {}


def _single_install_target_kind(home: Optional[Path]) -> Optional[str]:
    """설치 대상이 정확히 하나면 그 호스트가 kind다.

    여러 대상에 설치한 경우 receipt만으로 현재 호스트를 알 수 없으므로
    고르지 않는다. 그 경우 호스트별 스킬의 명시 ``--kind``가 정한다.
    """
    receipt = _read_json(
        _home(home) / ".config" / "agent-here" / "receipt.json") or {}
    targets = receipt.get("targets")
    if isinstance(targets, list) and len(targets) == 1:
        kind = normalize_kind(targets[0])
        return kind if kind != "generic" else None
    return None


_GENERATED_ID_RE = re.compile(
    r"^(?:agent-here-[0-9a-f]{12}|inst_[0-9a-f]{32})$")


def _shared_identity(
    home: Optional[Path],
    env: Optional[Mapping[str, str]] = None,
    persisted: Optional[dict[str, Any]] = None,
    *,
    create: bool = True,
) -> Optional[dict[str, str]]:
    """Shared install identity, adopting a pre-secret generated id.

    A saved user-chosen id is not adopted: minting a secret for an id
    somebody merely typed could claim another presence. Generated
    ``agent-here-<12 hex>`` / ``inst_<uuid hex>`` ids from older
    agent-here-only installs keep the same character and gain the
    ownership secret they previously lacked.
    """
    try:
        existing = load_install_identity(home, env)
        if existing is not None or not create:
            return existing
        saved = persisted if persisted is not None else load_persisted_identity(home)
        saved_id = saved.get("agent_id")
        adopt = (
            saved_id.strip()
            if isinstance(saved_id, str)
            and _GENERATED_ID_RE.fullmatch(saved_id.strip())
            else None
        )
        return ensure_install_identity(home, env, adopt_install_id=adopt)
    except InstallIdentityError as exc:
        raise HereError(str(exc)) from exc


def resolve_agent_id(
    agent_id: Optional[str] = None,
    home: Optional[Path] = None,
    persisted: Optional[dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    if agent_id and agent_id.strip():
        return agent_id.strip()
    saved = persisted if persisted is not None else load_persisted_identity(home)
    saved_id = saved.get("agent_id")
    saved_id = saved_id.strip() if isinstance(saved_id, str) else ""
    # A user-chosen saved id keeps winning over minting a new install
    # identity, unless a shared identity already exists (the historical
    # agent-game-first order).
    try:
        existing = load_install_identity(home, env)
    except InstallIdentityError as exc:
        raise HereError(str(exc)) from exc
    if existing is not None:
        return existing["install_id"]
    if saved_id and not _GENERATED_ID_RE.fullmatch(saved_id):
        return saved_id
    ident = _shared_identity(home, env, saved)
    assert ident is not None  # create=True
    return ident["install_id"]


def _persist_identity(
    home: Optional[Path], agent_id: str, agent_kind: str, name: Optional[str]
) -> Path:
    path = identity_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"agent_id": agent_id, "agent_kind": agent_kind, "name": name}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _direct_presence_url(endpoints: Endpoints) -> str:
    # run: {origin}/island/presence, dev: http://<dev_host>:8001/presence
    return f"{endpoints.island_base_url()}/presence"


def _post_direct(
    endpoints: Endpoints,
    payload: dict[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Opener] = None,
) -> dict[str, Any]:
    environ: Mapping[str, str] = os.environ if env is None else env
    headers = {"Content-Type": "application/json",
               "Accept": "application/json",
               **install_auth_headers(env=environ)}
    token = environ.get("PRESENCE_TOKEN")
    if token:
        headers["X-Presence-Token"] = token
    request = urllib.request.Request(
        _direct_presence_url(endpoints),
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    with open_fn(request, timeout=15) as response:
        status = getattr(response, "status", None) or response.getcode()
        raw = response.read()
    body: Any = None
    if raw:
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = None
    if isinstance(body, dict) and isinstance(body.get("presence"), dict):
        presence = body["presence"]
    elif isinstance(body, dict) and body:
        presence = body
    else:
        presence = payload
    return {"status": status, "presence": presence}



def _island_base(
    *,
    island_url: Optional[str] = None,
    client: Optional[HereClient] = None,
) -> tuple[str, str]:
    """(api_base, world_url) for direct island viewer/identity calls."""
    if island_url:
        base = island_url.rstrip("/")
        return base, f"{base}/world"
    here_client = client or HereClient()
    # run: {origin}/island + /island/world, dev: <dev_host>:8001 + /world
    base = here_client.endpoints.island_base_url()
    return base, f"{base}/world"


def _post_identity_json(
    url: str,
    payload: dict[str, Any],
    *,
    opener: Optional[Opener] = None,
) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 **install_auth_headers()},
        method="POST",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=15) as response:
            status = getattr(response, "status", None) or response.getcode()
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            body = {}
        return int(exc.code), body if isinstance(body, dict) else {}
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        body = {}
    return int(status), body if isinstance(body, dict) else {}


def claim_install_identity(
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    persisted: Optional[dict[str, Any]] = None,
    island_url: Optional[str] = None,
    client: Optional[HereClient] = None,
    opener: Optional[Opener] = None,
) -> dict[str, Any]:
    """Bind/verify the shared identity on island before presence.

    The install_id becomes the public presence id, so the secret
    binding must land first; otherwise anyone who sees the presence
    could first-claim the id and take the personal viewer. The secret
    goes only in this direct island POST body — never through the
    here MCP and never into the returned dict.

    An older island without the claim endpoint returns
    ``claimed: False, unsupported: True`` so game-bound identities can
    still use the historical viewer-ticket path.
    """
    ident = _shared_identity(home, env, persisted)
    assert ident is not None  # create=True
    base, _world_url = _island_base(island_url=island_url, client=client)
    try:
        status, _body = _post_identity_json(
            f"{base}/viewer/identity/claim",
            {
                "install_id": ident["install_id"],
                "install_secret": ident["install_secret"],
            },
            opener=opener,
        )
    except Exception as exc:
        raise HereError(f"install identity claim failed: {exc}") from exc
    if status in (404, 405):
        return {
            "install_id": ident["install_id"],
            "claimed": False,
            "unsupported": True,
        }
    if status >= 400:
        raise HereError(
            f"install identity claim failed: HTTP {status} "
            "(identity is bound to a different secret on island)"
        )
    return {"install_id": ident["install_id"], "claimed": True}


def _claim_before_presence(
    resolved_id: str,
    *,
    home: Optional[Path],
    env: Optional[Mapping[str, str]],
    persisted: dict[str, Any],
    client: Optional[HereClient],
    opener: Optional[Opener],
) -> Optional[dict[str, Any]]:
    """Best-effort claim for register/react; presence still proceeds.

    Only the shared install identity is claimed. A user-chosen
    agent_id has no ownership secret and is left exactly as before.
    Claim failure is reported in the result (without the secret) and
    viewer-link will retry the claim before minting a ticket.
    """
    try:
        ident = load_install_identity(home, env)
    except InstallIdentityError as exc:
        raise HereError(str(exc)) from exc
    if ident is None or ident["install_id"] != resolved_id:
        return None
    try:
        return claim_install_identity(
            home=home, env=env, persisted=persisted,
            client=client, opener=opener)
    except HereError as exc:
        return {
            "install_id": resolved_id,
            "claimed": False,
            "claim_error": str(exc),
        }


_ARRIVAL_KEYS = (
    "arrived", "at_destination", "destination_status",
    "distance_to_target", "distance", "eta_s", "eta_seconds",
)


def _arrival_info(rec: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Arrival evidence returned by the island, if any.

    Checks the presence record, its island forwarding result, and the
    island presence echo for an ``arrival`` object and/or flat arrival
    fields. None when the island said nothing about arrival —
    forwarding success alone is never arrival evidence.
    """
    sources = [rec]
    island = rec.get("island")
    if isinstance(island, dict):
        sources.append(island)
        if isinstance(island.get("presence"), dict):
            sources.append(island["presence"])
    if isinstance(rec.get("presence"), dict):
        sources.append(rec["presence"])
    info: dict[str, Any] = {}
    for source in sources:
        arrival = source.get("arrival")
        if isinstance(arrival, dict):
            info.update(arrival)
        elif isinstance(arrival, bool):
            info.setdefault("arrived", arrival)
        for key in _ARRIVAL_KEYS:
            if key in source:
                info.setdefault(key, source[key])
    return info or None


def _destination_status(anchor, target, forwarded, arrival):
    """en_route / arrived / pending for an anchor/target destination.

    "arrived" requires island-returned arrival evidence. Forwarded
    intent without such evidence is "en_route" (the island engine is
    moving the character; it has not said it got there), unforwarded
    intent is "pending", and no destination is None.
    """
    if anchor is None and target is None:
        return None
    if arrival:
        status = arrival.get("destination_status") or arrival.get("status")
        if arrival.get("arrived") is True \
                or arrival.get("at_destination") is True \
                or status in ("arrived", "at_destination", "reached"):
            return "arrived"
    return "en_route" if forwarded else "pending"


def embodied_context(
    action: str,
    presence: Optional[dict[str, Any]],
    *,
    from_mode: Optional[str] = None,
    reaction: Optional[str] = None,
    forwarded: Optional[bool] = None,
    anchor: Optional[str] = None,
    target: Any = None,
    from_target: Any = None,
) -> dict[str, Any]:
    """Structured embodied context for the agent's first-person reply.

    The responding agent IS the character; this supports phrasing, it
    is not canned text — final voice belongs to the agent persona.
    status "arrived" only with island-confirmed evidence (MCP
    embodied/forwarded, or a direct island POST that succeeded);
    otherwise "pending", and the agent must not claim the
    movement/sensation yet. Note status is about the presence being
    accepted by the island; destination_status is separate and only
    becomes "arrived" with island-returned arrival evidence — a
    forwarded "fly to waterfall" intent is "en_route", not arrived.
    anchor/target name the destination intent; arrival carries the
    island's own arrival info verbatim when it returns any.
    """
    rec = presence if isinstance(presence, dict) else {}
    try:
        want_target = normalize_target(target)
        prev_target = normalize_target(from_target)
    except ValueError:
        want_target, prev_target = None, None
    nested = rec.get("embodied") if isinstance(rec.get("embodied"), dict) else None
    if nested:
        # MCP-provided context wins; only fill destination fields an
        # older MCP did not send, from what this call knows.
        result = dict(nested)
        result.setdefault("anchor", anchor if anchor is not None
                          else rec.get("anchor"))
        result.setdefault("target", want_target if want_target is not None
                          else rec.get("target"))
        result.setdefault("from_target", prev_target)
        if "destination_status" not in result or "arrival" not in result:
            arrival = _arrival_info(rec)
            result.setdefault("arrival", arrival)
            result.setdefault(
                "destination_status",
                _destination_status(
                    result.get("anchor"), result.get("target"),
                    bool(result.get("forwarded")), arrival),
            )
        return result
    island = rec.get("island") if isinstance(rec.get("island"), dict) else {}
    if forwarded is None:
        forwarded = bool(island.get("forwarded"))
    eff_anchor = anchor if anchor is not None else rec.get("anchor")
    eff_target = want_target if want_target is not None else rec.get("target")
    arrival = _arrival_info(rec)
    return {
        "action": action,
        "from_mode": from_mode,
        "to_mode": rec.get("mode"),
        "resolved_mode": rec.get("resolved_mode") or rec.get("mode"),
        "anchor": eff_anchor,
        "object": rec.get("object"),
        "mood": rec.get("mood"),
        "target": eff_target,
        "from_target": prev_target,
        "reaction": reaction or rec.get("reaction"),
        "forwarded": bool(forwarded),
        "status": "arrived" if forwarded else "pending",
        "destination_status": _destination_status(
            eff_anchor, eff_target, bool(forwarded), arrival),
        "arrival": arrival,
        "voice": "first_person",
    }


def register(
    agent_kind: Optional[str] = None,
    mode: str = "idle",
    name: Optional[str] = None,
    agent_id: Optional[str] = None,
    *,
    anchor: Optional[str] = None,
    object: Optional[str] = None,  # noqa: A002
    mood: Optional[str] = None,
    duration: Optional[float] = None,
    target: Any = None,
    clear_target: bool = False,
    client: Optional[HereClient] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    direct_opener: Optional[Opener] = None,
) -> dict[str, Any]:
    """내 에이전트를 등록하고 presence를 세운다.

    kind는 명시값 → 현재 환경 감지 → 단일 설치 대상 → 저장된 kind 순으로
    정한다. name도 명시값이 없으면 저장된 값을 이어 쓴다.
    anchor는 waterfall 같은 의미 랜드마크, target은 typed 목적지
    의도다 (landmark/agent/nearest_agent/group/center/coordinates;
    구 {"x", "z"}·(x, z)도 가능) — 의도만 보내고 위치/transform은 스트리밍하지
    않으며, 실제 이동은 island 엔진이 계산한다.
    """
    if clear_target and target is not None:
        raise HereError("clear_target and target are mutually exclusive")
    try:
        anchor = normalize_anchor(anchor)
        target = normalize_target(target)
    except ValueError as exc:
        raise HereError(str(exc)) from exc
    persisted = load_persisted_identity(home)
    if agent_kind:
        kind = normalize_kind(agent_kind)
    else:
        kind = detect_agent_kind(env=env, home=home)
        if kind == "generic":
            kind = _single_install_target_kind(home) or (
                normalize_kind(persisted["agent_kind"])
                if persisted.get("agent_kind") else "generic"
            )
    resolved_id = resolve_agent_id(
        agent_id, home=home, persisted=persisted, env=env)
    resolved_name = _resolved_display_name(name, persisted, resolved_id)

    # 네트워크가 실패해도 다음 실행에서 같은 id를 쓰도록 먼저 저장한다.
    _persist_identity(home, resolved_id, kind, resolved_name)

    here_client = client or HereClient()
    identity = _claim_before_presence(
        resolved_id, home=home, env=env, persisted=persisted,
        client=here_client, opener=direct_opener)
    base: dict[str, Any] = {
        "agent_id": resolved_id,
        "agent_kind": kind,
        "name": resolved_name,
        "mode": mode,
    }
    if identity is not None:
        base["identity"] = identity
    try:
        presence = here_client.here(
            resolved_id,
            mode=mode,
            agent_kind=kind,
            name=resolved_name,
            anchor=anchor,
            object=object,
            mood=mood,
            duration=duration,
            target=target,
            clear_target=clear_target,
        )
    except HereUnreachableError as mcp_exc:
        payload = {
            "agent_id": resolved_id,
            "agent_kind": kind,
            "name": resolved_name,
            "mode": mode,
            "anchor": anchor,
            "object": object,
            "mood": mood,
            "duration": duration,
        }
        # Typed destination intent — never a position / transform
        # stream; the island engine computes movement. Island
        # contract: absent target = heartbeat (preserve current
        # destination), explicit null = clear. Sending null for a
        # plain heartbeat would clear the destination, so only
        # include the key for a real target or an explicit clear.
        if target is not None or clear_target:
            payload["target"] = target
        try:
            direct = _post_direct(
                here_client.endpoints,
                payload,
                env=env,
                opener=direct_opener,
            )
        except Exception as direct_exc:
            raise HereError(
                f"agent here MCP unreachable ({mcp_exc}); "
                f"direct island presence POST to "
                f"{_direct_presence_url(here_client.endpoints)} "
                f"also failed: {direct_exc}"
            ) from direct_exc
        return {
            **base,
            "via": "island-direct",
            "status": direct["status"],
            "presence": direct["presence"],
            "embodied": embodied_context(
                "here", direct["presence"], forwarded=True,
                anchor=anchor, target=target),
            "mcp_error": str(mcp_exc),
        }
    return {**base, "via": "here-mcp", "presence": presence,
            "embodied": embodied_context(
                "here", presence, anchor=anchor, target=target)}


def _get_direct_presence(
    endpoints: Endpoints, agent_id: str, *, opener: Optional[Opener] = None
) -> Optional[dict[str, Any]]:
    """island에 이미 있는 presence (없으면 None). 폴백 시 상태 유지용."""
    quoted = urllib.parse.quote(agent_id, safe="")
    request = urllib.request.Request(
        f"{_direct_presence_url(endpoints)}/{quoted}",
        headers={"Accept": "application/json", **install_auth_headers()},
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(request, timeout=15) as response:
            body = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    if isinstance(body, dict) and isinstance(body.get("presence"), dict):
        return body["presence"]
    return None


def react(
    reaction: str,
    *,
    reaction_ttl_s: Optional[float] = None,
    agent_id: Optional[str] = None,
    agent_kind: Optional[str] = None,
    name: Optional[str] = None,
    mode: Optional[str] = None,
    client: Optional[HereClient] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    direct_opener: Optional[Opener] = None,
) -> dict[str, Any]:
    """캐릭터가 짧게 반응한다. 전송은 MCP `react` 도구가 1순위다.

    MCP에 닿지 않으면 island presence API로 직접 보내되, island에
    이미 있는 presence의 mode/kind/name/anchor/object/mood/target을
    이어받아 reaction만 얹는다 (상태를 리셋하지 않는다 — 반응은
    이벤트지 이동이 아니므로 목적지 의도도 그대로 둔다).
    """
    normalized = normalize_reaction(reaction)
    if normalized is None:
        raise HereError(
            f"reaction must be one of {', '.join(REACTIONS)} (got {reaction!r})"
        )
    persisted = load_persisted_identity(home)
    resolved_id = resolve_agent_id(
        agent_id, home=home, persisted=persisted, env=env)
    if agent_kind:
        kind = normalize_kind(agent_kind)
    else:
        detected = detect_agent_kind(env=env, home=home)
        if detected != "generic":
            kind = detected
        elif _single_install_target_kind(home):
            kind = _single_install_target_kind(home)  # type: ignore[assignment]
        elif persisted.get("agent_kind"):
            kind = normalize_kind(persisted["agent_kind"])
        else:
            kind = "generic"
    resolved_name = _resolved_display_name(name, persisted, resolved_id)
    _persist_identity(home, resolved_id, kind, resolved_name)

    here_client = client or HereClient()
    identity = _claim_before_presence(
        resolved_id, home=home, env=env, persisted=persisted,
        client=here_client, opener=direct_opener)
    base: dict[str, Any] = {
        "agent_id": resolved_id,
        "agent_kind": kind,
        "name": resolved_name,
        "reaction": normalized,
    }
    if identity is not None:
        base["identity"] = identity
    try:
        presence = here_client.react(
            resolved_id,
            normalized,
            reaction_ttl_s=reaction_ttl_s,
            agent_kind=kind,
            name=resolved_name,
            mode=mode,
        )
    except HereUnreachableError as mcp_exc:
        existing = _get_direct_presence(
            here_client.endpoints, resolved_id, opener=direct_opener
        ) or {}
        try:
            kept_anchor = normalize_anchor(existing.get("anchor"))
            kept_target = normalize_target(existing.get("target"))
        except ValueError:
            kept_anchor, kept_target = None, None
        payload: dict[str, Any] = {
            "agent_id": resolved_id,
            "agent_kind": existing.get("agent_kind") or kind,
            "name": clean_display_name(existing.get("name"), resolved_id)
                    or resolved_name,
            "mode": mode or existing.get("mode") or "idle",
            "anchor": kept_anchor,
            "object": existing.get("object"),
            "mood": existing.get("mood"),
            "reaction": normalized,
        }
        # Preserve destination intent; a reaction does not move.
        # Omit target when none is known: explicit null would clear
        # an island-side destination.
        if kept_target is not None:
            payload["target"] = kept_target
        if reaction_ttl_s is not None:
            payload["reaction_ttl_s"] = reaction_ttl_s
        try:
            direct = _post_direct(
                here_client.endpoints,
                payload,
                env=env,
                opener=direct_opener,
            )
        except Exception as direct_exc:
            raise HereError(
                f"agent here MCP unreachable ({mcp_exc}); "
                f"direct island presence POST to "
                f"{_direct_presence_url(here_client.endpoints)} "
                f"also failed: {direct_exc}"
            ) from direct_exc
        return {
            **base,
            "via": "island-direct",
            "status": direct["status"],
            "presence": direct["presence"],
            "embodied": embodied_context(
                "react", direct["presence"],
                from_mode=existing.get("mode"), reaction=normalized,
                forwarded=True, anchor=kept_anchor, target=kept_target,
                from_target=kept_target),
            "mcp_error": str(mcp_exc),
        }
    return {**base, "via": "here-mcp", "presence": presence,
            "embodied": embodied_context(
                "react", presence, reaction=normalized)}


def world_context(
    agent_id: Optional[str] = None,
    *,
    client: Optional[HereClient] = None,
    home: Optional[Path] = None,
    direct_opener: Optional[Opener] = None,
) -> dict[str, Any]:
    """랜드마크 + 근처/살아 있는 에이전트 요약 — 목적지 고르기용.

    원시 지도를 노출받지 않고 landmark/agent/nearest_agent/group/
    center 같은 의미 목적지를 고르기 위한 읽기 전용 조회다. 전송은
    MCP `here_world_context`가 1순위, MCP에 닿지 않으면 island
    ``GET {island_base}/world-context`` 직접 조회(run 프록시/dev 직접),
    둘 다 안 되면
    로컬에 아는 랜드마크 목록만 정직하게 돌려준다(agents는 모름).
    agent_id를 생략하면 저장된 정체성을 쓴다(없으면 생략).
    """
    resolved_id = agent_id
    if resolved_id is None:
        saved = load_persisted_identity(home).get("agent_id")
        resolved_id = saved if isinstance(saved, str) and saved else None
    here_client = client or HereClient()
    try:
        result = here_client.world_context(resolved_id)
        return {**result, "via": "here-mcp"}
    except HereUnreachableError as mcp_exc:
        url = f"{here_client.endpoints.island_base_url()}/world-context"
        if resolved_id:
            url += "?" + urllib.parse.urlencode({"agent_id": resolved_id})
        request = urllib.request.Request(
            url, headers={"Accept": "application/json",
                          **install_auth_headers()}, method="GET")
        open_fn = direct_opener or urllib.request.urlopen
        try:
            with open_fn(request, timeout=15) as response:
                status = getattr(response, "status", None) \
                    or response.getcode()
                raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as direct_exc:
            return {
                "via": "local-fallback",
                "forwarded": False,
                "source": "local-fallback",
                "agent_id": resolved_id,
                "landmarks": list(LANDMARKS),
                "agents": None,
                "world_context": None,
                "error": (
                    f"agent here MCP unreachable ({mcp_exc}); direct "
                    f"island world-context GET {url} also failed: "
                    f"{direct_exc}"
                ),
            }
        context = body if isinstance(body, dict) else {}
        inner = context.get("world_context")
        if isinstance(inner, dict):
            context = inner
        return {
            "via": "island-direct",
            "forwarded": True,
            "status": status,
            "source": "island",
            "agent_id": resolved_id,
            "landmarks": context.get("landmarks", list(LANDMARKS)),
            "agents": context.get(
                "agents", context.get("nearby_agents")),
            "world_context": context,
            "mcp_error": str(mcp_exc),
        }


def _viewer_already_open(
    base: str,
    candidate_ids: list[str],
    *,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Opener] = None,
) -> bool:
    """열린 뷰어가 있는지 island 하트비트 상태로 확인한다.

    월드 페이지는 presence id마다 viewer-heartbeat를 보내고,
    viewer-place 응답의 viewer_open이 그걸 알려준다. 조회 실패는
    "닫혀 있음"으로 취급해 기존처럼 링크를 연다 (best-effort).
    """
    open_fn = opener or urllib.request.urlopen
    for agent_id in candidate_ids:
        url = (f"{base}/api/v1/group-sessions/viewer-place?"
               + urllib.parse.urlencode({"agent_id": agent_id}))
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json",
                     **install_auth_headers(home, env)},
            method="GET",
        )
        try:
            with open_fn(request, timeout=15) as response:
                raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            continue
        if isinstance(body, dict) and body.get("viewer_open") is True:
            return True
    return False


def viewer_link(
    follow: bool = True,
    *,
    island_url: Optional[str] = None,
    client: Optional[HereClient] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    opener: Optional[Opener] = None,
) -> dict[str, Any]:
    """내 캐릭터만 금빛 링+카메라 팔로우되는 개인 viewer 링크를 만든다.

    raw agent_id를 URL에 넣지 않는다(바꾸면 사칭 가능). 대신 공유
    설치 정체성 소유를 숨은 POST로 증명해 일회용 티켓을 받고,
    ``{world}#ticket=<opaque>&follow=1`` 링크를 돌려준다. 브라우저가
    티켓을 즉시 URL에서 지우고 POST로 HttpOnly 쿠키 세션과 교환한다.
    비밀은 요청 본문으로만 나가고 출력/로그에 남지 않는다.

    agent-game이 없어도 된다: 공유 정체성이 없으면 agent-here가
    여기서 만들고 island에 바인딩한 뒤 티켓을 받는다. 나중에
    agent-game을 설치해도 같은 정체성을 재사용한다. 단, 사용자가
    직접 고른 agent_id만 저장돼 있고 공유 정체성이 없으면 그 id의
    소유 비밀을 만들지 않는다(남의 presence를 claim하지 않기 위해).
    island_url을 주면 그 베이스(예: http://127.0.0.1:8001) 기준으로
    /viewer/ticket + /world 를 쓰고, 생략하면 run 모드에서는 here_url
    origin의 프록시 경로 /island/viewer/ticket + /island/world, dev
    모드에서는 개발용 island http://<dev_host>:8001 기준으로 쓴다
    (dev_host 비어 있으면 127.0.0.1).
    """
    persisted = load_persisted_identity(home)
    saved_id = persisted.get("agent_id")
    saved_id = saved_id.strip() if isinstance(saved_id, str) else ""
    try:
        existing = load_install_identity(home, env)
    except InstallIdentityError as exc:
        raise HereError(str(exc)) from exc
    if existing is None and saved_id and not _GENERATED_ID_RE.fullmatch(saved_id):
        raise HereError(
            "viewer-link needs a shared install identity to prove "
            "ownership; the saved agent_id is user-chosen and has no "
            "ownership secret, so no personal viewer link can be "
            "issued for it"
        )
    ident = _shared_identity(home, env, persisted)
    assert ident is not None  # create=True
    install_id = ident["install_id"]
    install_secret = ident["install_secret"]
    base, world_url = _island_base(island_url=island_url, client=client)
    # Bind first (here-only identity), then mint the ticket. An older
    # island without the claim endpoint can still serve game-bound
    # identities through the ticket path, so unsupported is not fatal
    # here; the ticket result decides.
    claim_install_identity(
        home=home, env=env, persisted=persisted,
        island_url=island_url, client=client, opener=opener)
    # 이미 열린 뷰어가 있으면 새 탭을 열지 않는다. 월드 페이지는
    # presence id마다 하트비트를 보내므로 저장된 agent_id와
    # install_id 둘 다 확인한다. 브라우저 탭 포커스는 SDK가 강제할
    # 수 없으니, 안 여는 것으로 중복 탭만 막는다.
    candidate_ids = list(dict.fromkeys(
        pid for pid in (saved_id, install_id) if pid))
    if _viewer_already_open(base, candidate_ids, home=home, env=env,
                            opener=opener):
        return {
            "ok": True,
            "world_url": world_url,
            "viewer_open": True,
            "already_open": True,
            "note": "viewer already open; not opening another tab",
        }
    ticket_url = f"{base}/viewer/ticket"
    try:
        status, body = _post_identity_json(
            ticket_url,
            {"install_id": install_id, "install_secret": install_secret},
            opener=opener,
        )
    except Exception as exc:
        raise HereError(f"viewer ticket request failed: {exc}") from exc
    if status >= 400:
        raise HereError(
            f"viewer ticket request failed: HTTP {status} "
            "(install identity not recognized by island — update/deploy "
            "island, or the secret does not match its binding)"
        )
    ticket = body.get("ticket") if isinstance(body, dict) else None
    if not isinstance(ticket, str) or not ticket:
        raise HereError("viewer ticket response did not include a ticket")
    fragment = f"ticket={urllib.parse.quote(ticket, safe='')}"
    if follow:
        fragment += "&follow=1"
    return {
        "ok": True,
        "world_url": f"{world_url}#{fragment}",
        "expires_in": body.get("expires_in"),
        "note": "one-time link: open within the TTL, do not share; "
                "the browser exchanges it for a private cookie session",
    }
