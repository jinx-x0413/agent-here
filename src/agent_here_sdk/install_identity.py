"""Shared install identity for agent-here and agent-game.

One install has one identity, whichever SDK is installed first. The
canonical file intentionally stays at the historical agent-game path::

    ~/.config/agent-game-sdk/agent/install_identity.json

That path is now a shared-identity location, not proof that agent-game
is installed: agent-here creates it when absent, agent-game reuses it
verbatim when installed later, and agent-here reuses an existing
agent-game identity without minting a second one. ``AGENT_GAME_AGENT_DIR``
keeps the same override agent-game uses for its agent directory.

Contents (mode 0600 where the OS supports it)::

    {"install_id": "inst_<uuid4 hex>",
     "install_secret": "<random token>",
     "created_at": "<ISO-8601 UTC>"}

The secret is an ownership proof for island registration/viewer
tickets. It is never copied into ``~/.config/agent-here/agent.json``,
printed, or returned in SDK results. A partial/corrupt identity file
is never silently regenerated: island may already be bound to the
half that exists, and a fresh secret would mismatch it forever.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

FILENAME = "install_identity.json"
LEGACY_FILENAME = "instance_id.txt"


class InstallIdentityError(RuntimeError):
    """Shared identity exists but cannot safely be reused."""


def _home(home: Optional[Path]) -> Path:
    return Path(home) if home is not None else Path.home()


def identity_dir(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Directory holding the shared identity.

    ``AGENT_GAME_AGENT_DIR`` is the existing agent-game override. When
    a caller passes an explicit ``home`` (tests, embedded use) and no
    env mapping, do not let the process environment leak into that
    isolated home.
    """
    environ: Mapping[str, str]
    if env is not None:
        environ = env
    elif home is None:
        environ = os.environ
    else:
        environ = {}
    override = (environ.get("AGENT_GAME_AGENT_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return _home(home) / ".config" / "agent-game-sdk" / "agent"


def identity_path(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    return identity_dir(home, env) / FILENAME


def legacy_path(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    return identity_dir(home, env) / LEGACY_FILENAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_install_id() -> str:
    return f"inst_{uuid.uuid4().hex}"


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


def _read_existing(
    home: Optional[Path], env: Optional[Mapping[str, str]]
) -> Optional[dict[str, Any]]:
    path = identity_path(home, env)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise InstallIdentityError(
            f"{path} is unreadable/corrupt; refusing to regenerate the "
            "shared install identity silently"
        ) from exc
    if not isinstance(data, dict):
        raise InstallIdentityError(
            f"{path} does not contain a JSON object; refusing to "
            "regenerate the shared install identity silently"
        )
    return data


def _valid_identity(data: Optional[dict[str, Any]]) -> Optional[dict[str, str]]:
    if not data:
        return None
    install_id = str(data.get("install_id") or "").strip()
    install_secret = str(data.get("install_secret") or "").strip()
    if not (install_id and install_secret):
        return None
    return {
        "install_id": install_id,
        "install_secret": install_secret,
        "created_at": str(data.get("created_at") or ""),
    }


def load_install_identity(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[dict[str, str]]:
    """Existing valid identity without creating anything.

    Partial/corrupt files raise instead of looking absent; treating
    them as absent would mint a competing identity.
    """
    data = _read_existing(home, env)
    if data is None:
        return None
    ident = _valid_identity(data)
    if ident is None:
        raise InstallIdentityError(
            f"{identity_path(home, env)} is incomplete; refusing to "
            "regenerate the missing half silently"
        )
    return ident


def _write_identity(
    home: Optional[Path],
    env: Optional[Mapping[str, str]],
    ident: dict[str, str],
) -> Path:
    directory = identity_dir(home, env)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / FILENAME
    fd, tmp = tempfile.mkstemp(
        dir=str(directory), prefix=".install_identity.", suffix=".tmp")
    try:
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass  # Windows etc.: best effort, ACLs are the OS's business
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ident, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    return path


class _IdentityLock:
    """Cross-process lock shared with agent-game's identity writer."""

    def __init__(
        self,
        home: Optional[Path],
        env: Optional[Mapping[str, str]],
    ) -> None:
        self._lock = identity_dir(home, env) / ".install_identity.lock"
        self._fd: Optional[int] = None

    def __enter__(self) -> "_IdentityLock":
        import time as _time

        self._lock.parent.mkdir(parents=True, exist_ok=True)
        deadline = _time.monotonic() + 10.0
        while True:
            try:
                self._fd = os.open(
                    str(self._lock),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                os.write(self._fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    age = _time.time() - self._lock.stat().st_mtime
                except OSError:
                    age = 0.0
                if age > 30.0 or _time.monotonic() >= deadline:
                    try:
                        self._lock.unlink()
                    except OSError:
                        pass
                    if _time.monotonic() >= deadline and age <= 30.0:
                        self._fd = None
                        return self
                    continue
                _time.sleep(0.05)

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            try:
                self._lock.unlink()
            except OSError:
                pass


def _legacy_id(
    home: Optional[Path], env: Optional[Mapping[str, str]]
) -> str:
    path = legacy_path(home, env)
    try:
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def _sync_legacy_id(
    home: Optional[Path],
    env: Optional[Mapping[str, str]],
    install_id: str,
) -> None:
    """Keep agent-game's legacy instance_id.txt mirror in sync."""
    directory = identity_dir(home, env)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / LEGACY_FILENAME
    try:
        current = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    except OSError:
        current = ""
    if current == install_id:
        return
    fd, tmp = tempfile.mkstemp(
        dir=str(directory), prefix=".instance_id.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(install_id)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def ensure_install_identity(
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    *,
    adopt_install_id: Optional[str] = None,
) -> dict[str, str]:
    """Return the shared identity, creating it exactly once.

    Existing valid identity (from either SDK) is returned verbatim.
    ``adopt_install_id`` is only for migrating an id this SDK already
    generated and persisted before it had an ownership secret; it is
    ignored when a shared identity or legacy instance id already
    exists.
    """
    with _IdentityLock(home, env):
        existing = load_install_identity(home, env)
        if existing is not None:
            try:
                os.chmod(identity_path(home, env), 0o600)
            except Exception:
                pass
            _sync_legacy_id(home, env, existing["install_id"])
            return existing

        install_id = (
            _legacy_id(home, env)
            or (adopt_install_id or "").strip()
            or _new_install_id()
        )
        ident = {
            "install_id": install_id,
            "install_secret": _new_secret(),
            "created_at": _now_iso(),
        }
        _write_identity(home, env, ident)
        _sync_legacy_id(home, env, install_id)
        return ident
