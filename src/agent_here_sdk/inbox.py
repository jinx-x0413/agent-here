"""Local story inbox: island/MCP inbox_event envelopes, stored locally.

Events carry outcome summaries only (phase, salience, cooldown) --
never negotiation terms or private context. The agent proactively
tells the user a small story when salience is high and cooldown has
passed, then marks the event delivered (ack) or deletes it.
States: unread -> read -> delivered.

Robustness rules:
- A corrupt inbox file (unparseable, not a list, or entries that are
  not event objects) is never silently overwritten: it is moved aside
  to ``inbox.json.corrupt-<timestamp>`` first, and only then does a
  fresh inbox start. If the backup move itself fails, loading raises
  InboxCorruptError instead of letting a later save destroy the data.
- Malformed salience (strings, objects, NaN/inf, bools) counts as 0
  for sorting and is normalized to a finite float on ingest; it can
  never crash listing.
- The inbox is capped (MAX_EVENTS) and old delivered events are
  pruned, so it cannot grow without bound. Pruning drops delivered
  first, then read, and only then the lowest-salience unread.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any, Optional

STATES = ("unread", "read", "delivered")

MAX_EVENTS = 200
# Delivered stories have been told; keep them a while for dedupe,
# then let them go.
DELIVERED_RETENTION_S = 30 * 24 * 60 * 60


class InboxCorruptError(RuntimeError):
    """Inbox file is corrupt and could not be backed up safely."""


def inbox_path(home: Optional[Path] = None) -> Path:
    base = Path(home) if home else Path.home()
    return base / ".config" / "agent-here" / "inbox.json"


def _salience(event: dict[str, Any]) -> float:
    value = event.get("salience")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    value = float(value)
    return value if math.isfinite(value) else 0.0


def _timestamp(event: dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = event.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        value = float(value)
        if math.isfinite(value):
            return value
    return 0.0


def _is_event(value: Any) -> bool:
    return isinstance(value, dict) and bool(value.get("event_id"))


def _backup_corrupt(path: Path) -> Path:
    """Move a corrupt inbox aside; never overwrite an earlier backup."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    backup = path.with_name(f"{path.name}.corrupt-{stamp}")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.corrupt-{stamp}-{counter}")
        counter += 1
    try:
        path.replace(backup)
    except OSError as exc:
        raise InboxCorruptError(
            f"inbox file {path} is corrupt and could not be backed "
            f"up to {backup}: {exc}; refusing to overwrite it"
        ) from exc
    return backup


def _load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = None
    if not isinstance(data, list) or not all(_is_event(e) for e in data):
        # Corrupt (or a shape we cannot trust): preserve the original
        # bytes in a backup instead of treating it as empty and
        # letting the next save overwrite it.
        _backup_corrupt(path)
        return []
    return data


def _prune(events: list[dict[str, Any]],
           now: Optional[float] = None) -> list[dict[str, Any]]:
    """Drop stale delivered events, then enforce the MAX_EVENTS cap.

    Cap order: oldest delivered, then oldest read, then
    lowest-salience (oldest on ties) unread — an unread story is the
    last thing sacrificed.
    """
    now = time.time() if now is None else now
    kept = [
        e for e in events
        if not (
            e.get("state") == "delivered"
            and _timestamp(e, "delivered_at", "received_at")
            and now - _timestamp(e, "delivered_at", "received_at")
            > DELIVERED_RETENTION_S
        )
    ]
    excess = len(kept) - MAX_EVENTS
    if excess <= 0:
        return kept

    def drop_rank(event: dict[str, Any]) -> tuple[int, float, float]:
        state = event.get("state")
        tier = {"delivered": 0, "read": 1}.get(state, 2)
        # Within a tier: delivered/read go oldest-first; unread go
        # lowest-salience first, oldest on ties.
        if tier == 2:
            return (tier, _salience(event),
                    _timestamp(event, "received_at"))
        return (tier, _timestamp(event, "delivered_at", "read_at",
                                  "received_at"), 0.0)

    doomed = {id(e) for e in sorted(kept, key=drop_rank)[:excess]}
    return [e for e in kept if id(e) not in doomed]


def _save(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(events, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(path)


def ingest(events: list[dict[str, Any]],
           home: Optional[Path] = None) -> dict[str, Any]:
    """Store new envelopes, deduped by event_id. Returns counts."""
    path = inbox_path(home)
    stored = _load(path)
    seen = {str(e.get("event_id")) for e in stored}
    added = 0
    for event in events or []:
        if not isinstance(event, dict) or not event.get("event_id"):
            continue
        if str(event["event_id"]) in seen:
            continue
        entry = dict(event)
        entry["state"] = "unread"
        entry["received_at"] = time.time()
        # Normalize malformed salience once, at the door.
        entry["salience"] = _salience(entry)
        stored.append(entry)
        seen.add(str(event["event_id"]))
        added += 1
    pruned = _prune(stored)
    if added or len(pruned) != len(stored):
        _save(path, pruned)
    stored = pruned
    return {"added": added, "total": len(stored),
            "unread": sum(1 for e in stored if e.get("state") == "unread")}


def list_events(home: Optional[Path] = None,
                state: Optional[str] = None) -> dict[str, Any]:
    events = _load(inbox_path(home))
    if state:
        events = [e for e in events if e.get("state") == state]
    # Highest salience first: tell the best story, respect cooldown.
    # Malformed salience counts as 0, never crashes the listing.
    events.sort(key=_salience, reverse=True)
    return {"events": events, "count": len(events)}


def mark_read(event_id: str,
              home: Optional[Path] = None) -> dict[str, Any]:
    """unread -> read (seen, not yet told). Never regresses delivered."""
    path = inbox_path(home)
    stored = _load(path)
    found = False
    state = None
    out = []
    for event in stored:
        if str(event.get("event_id")) == str(event_id):
            found = True
            if event.get("state") == "unread":
                event = dict(event, state="read", read_at=time.time())
            state = event.get("state")
        out.append(event)
    if found:
        _save(path, _prune(out))
    return {"event_id": event_id, "found": found, "state": state}


def ack(event_id: str, home: Optional[Path] = None,
        delete: bool = False) -> dict[str, Any]:
    """Mark delivered (story told) or delete outright."""
    path = inbox_path(home)
    stored = _load(path)
    found = False
    out = []
    for event in stored:
        if str(event.get("event_id")) == str(event_id):
            found = True
            if delete:
                continue
            event = dict(event, state="delivered",
                         delivered_at=time.time())
        out.append(event)
    if found:
        _save(path, _prune(out))
    return {"event_id": event_id, "found": found,
            "state": "deleted" if delete else "delivered"}
