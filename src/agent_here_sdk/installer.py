"""Skill installer: put the agent-here SKILL.md into each agent host.

Mirrors agent-game-sdk's installer target pattern (numbered multi-select,
remembered choice, detected-host default) so both SDKs behave the same:

  opencode: ~/.config/opencode/skills/agent-here/SKILL.md
  claude:   ~/.claude/skills/agent-here/SKILL.md
  codex:    ~/.codex/skills/agent-here/SKILL.md
  hermes:   ~/.hermes/skills/agent-here/SKILL.md
  pi:       ~/.pi/agent/skills/agent-here/SKILL.md
            (PI_CODING_AGENT_DIR가 설정 디렉터리를 덮으면 그 아래 skills/)
  openclaw: print-only (no known skill dir; copy manually)

Receipt: ~/.config/agent-here/receipt.json (remembered target choice).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

SKILL_SRC = Path(__file__).resolve().parent / "skill" / "SKILL.md"

TARGET_CHOICES = (
    ("opencode", "OpenCode"),
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("hermes", "Hermes"),
    ("pi", "Pi"),
    ("openclaw", "OpenClaw"),
)
_TARGET_HOME_DIRS = {
    "opencode": (".config", "opencode"),
    "claude": (".claude",),
    "codex": (".codex",),
    "hermes": (".hermes",),
    "pi": (".pi", "agent"),
    "openclaw": (".openclaw",),
}
_TARGET_COMMANDS = {
    "opencode": "opencode", "claude": "claude", "codex": "codex",
    "hermes": "hermes", "pi": "pi", "openclaw": "openclaw",
}
_SKILL_REL = {
    "opencode": (".config", "opencode", "skills", "agent-here"),
    "claude": (".claude", "skills", "agent-here"),
    "codex": (".codex", "skills", "agent-here"),
    "hermes": (".hermes", "skills", "agent-here"),
    "pi": (".pi", "agent", "skills", "agent-here"),
}


def pi_config_dir(home: Optional[Path] = None,
                  env: Optional[Mapping[str, str]] = None) -> Path:
    """Pi 설정 디렉터리: PI_CODING_AGENT_DIR가 ~/.pi/agent를 덮는다."""
    environ = os.environ if env is None else env
    override = (environ.get("PI_CODING_AGENT_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    return (home or Path.home()) / ".pi" / "agent"


def skill_dir(target: str, home: Optional[Path] = None,
              env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    if target == "pi":
        return pi_config_dir(home, env) / "skills" / "agent-here"
    rel = _SKILL_REL.get(target)
    if rel is None:
        return None
    return (home or Path.home()).joinpath(*rel)


def _receipt_path(home: Optional[Path] = None) -> Path:
    return (home or Path.home()) / ".config" / "agent-here" / "receipt.json"


def _load_receipt(home: Optional[Path] = None) -> dict:
    try:
        return json.loads(_receipt_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_receipt(targets: list[str], home: Optional[Path] = None) -> None:
    path = _receipt_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"targets": targets,
                 "target_choice": "none" if not targets else "picked"},
                ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError:
        pass  # remembering is best-effort; the skill copy already happened


def detect_targets(home: Optional[Path] = None,
                   env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Agent hosts present: home config dir or command on PATH.

    Pi는 PI_CODING_AGENT_DIR가 가리키는 설정 디렉터리도 본다.
    """
    base = home or Path.home()
    found = []
    for name, _ in TARGET_CHOICES:
        config = (pi_config_dir(home, env) if name == "pi"
                  else base.joinpath(*_TARGET_HOME_DIRS[name]))
        if config.exists() or shutil.which(_TARGET_COMMANDS[name]):
            found.append(name)
    return found


def parse_target_choice(text: str, detected: list[str]) -> Optional[list[str]]:
    """Numbered answer: "1", "1,3", Enter (= detected). Next numbers are
    전부 / 없음. None on garbage so the prompt re-asks."""
    names = [n for n, _ in TARGET_CHOICES]
    all_no, none_no = len(names) + 1, len(names) + 2
    text = (text or "").strip()
    if not text:
        return list(detected)
    picked: list[str] = []
    for part in text.replace(" ", ",").split(","):
        if not part:
            continue
        if not part.isdigit():
            return None
        no = int(part)
        if no == none_no:
            return []
        if no == all_no:
            return list(names)
        if not 1 <= no <= len(names):
            return None
        if names[no - 1] not in picked:
            picked.append(names[no - 1])
    return picked or None


def prompt_for_targets(ask: Any = None, detected: Optional[list[str]] = None,
                       out: Any = None) -> list[str]:
    ask = ask or input
    out = out or print
    detected = detect_targets() if detected is None else detected
    names = [n for n, _ in TARGET_CHOICES]
    out("")
    out("agent-here 스킬을 어느 에이전트에 설치할까요? 번호를 골라주세요.")
    for i, (name, label) in enumerate(TARGET_CHOICES, 1):
        mark = " (감지됨)" if name in detected else ""
        out(f"  {i}) {label}{mark}")
    out(f"  {len(names) + 1}) 전부")
    out(f"  {len(names) + 2}) 없음 (SDK만 설치)")
    hint = ", ".join(dict(TARGET_CHOICES)[d] for d in detected) or "없음"
    for _ in range(5):
        try:
            answer = ask(f"번호 입력 (여러 개는 1,3 처럼, Enter = 감지된 에이전트: {hint}): ")
        except EOFError:
            return list(detected)
        picked = parse_target_choice(str(answer), detected)
        if picked is not None:
            return picked
        out("번호로 다시 입력해주세요. 예: 1 또는 1,3")
    return list(detected)


def resolve_targets(target: Any = "", *, ask: Any = None,
                    is_tty: Optional[bool] = None, choose: bool = False,
                    home: Optional[Path] = None,
                    env: Optional[Mapping[str, str]] = None) -> list[str]:
    """Explicit --target wins; else remembered receipt choice; first
    install on a TTY asks (numbered); non-interactive takes detected."""
    if target:
        if isinstance(target, str):
            picked = [t.strip() for t in target.split(",") if t.strip()]
        else:
            picked = list(target)
        return [] if picked == ["none"] else picked
    receipt = _load_receipt(home)
    if not choose:
        remembered = receipt.get("targets")
        if isinstance(remembered, list) and remembered:
            return list(remembered)
        if receipt.get("target_choice") == "none":
            return []
    tty = sys.stdin.isatty() if is_tty is None else is_tty
    if tty:
        return prompt_for_targets(ask=ask,
                                  detected=detect_targets(home, env))
    return detect_targets(home, env)


def render_skill(target: str) -> str:
    """호스트별 SKILL.md. 설치 대상이 곧 캐릭터 kind다.

    같은 PC에 여러 에이전트가 설치돼 있으면 설정 디렉터리만으로 현재
    호스트를 알 수 없다. 그래서 각 호스트에 복사되는 스킬에는 그
    호스트의 kind를 register 명령에 고정한다.
    """
    text = SKILL_SRC.read_text(encoding="utf-8")
    text = text.replace(
        "agent-here register --kind <kind> --mode idle",
        f"agent-here register --kind {target} --mode idle",
    )
    marker = "# Agent Here — presence in the island world\n"
    note = (
        marker
        + f"\n**Host identity: you are `{target}`.** Always pass "
        + f"`--kind {target}` to `agent-here register`, `here`, and "
        + "`react`; never omit it or let auto-detection guess another "
        + "installed agent on this machine.\n"
    )
    return text.replace(marker, note, 1)


CODEX_NETWORK_GUIDANCE = (
    "Codex network permission: island/MCP need external HTTPS/WebSocket. "
    "Ask the user to allow this session only, then restart Codex with "
    "codex --sandbox workspace-write --ask-for-approval on-request "
    "-c 'sandbox_workspace_write.network_access=true'. "
    "Do not edit global Codex config; without approval connection will fail."
)

def install_skill(target: str, home: Optional[Path] = None,
                  env: Optional[Mapping[str, str]] = None) -> str:
    dest = skill_dir(target, home, env)
    if dest is None:
        return (f"{target}: skill dir N/A (manual: copy {SKILL_SRC} "
                "to the agent's skills folder)")
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "SKILL.md").write_text(render_skill(target), encoding="utf-8")
    msg = f"{target}: skill -> {dest / 'SKILL.md'}"
    return msg + ("\n" + CODEX_NETWORK_GUIDANCE if target == "codex" else "")


def install_skills(target: Any = "", *, ask: Any = None,
                   is_tty: Optional[bool] = None, choose: bool = False,
                   home: Optional[Path] = None,
                   env: Optional[Mapping[str, str]] = None) -> dict:
    """Resolve targets, copy SKILL.md into each, remember the choice."""
    targets = resolve_targets(target, ask=ask, is_tty=is_tty,
                              choose=choose, home=home, env=env)
    results = [install_skill(t, home, env) for t in targets]
    _save_receipt(targets, home)
    return {"targets": targets, "results": results}


# --- CLI on PATH (agent-game installer와 동일 패턴) -----------------------
# 예전 pip 설치본이 PATH 앞쪽에 남아 새 커맨드(update 등)가 없는 옛
# agent-here가 잡히는 사고를 막는다: ~/.local/bin/agent-here 를 클론
# .venv 의 실행파일로 심링크해 항상 클론 코드가 실행되게 한다.

def _backup(p: Path) -> Optional[Path]:
    if p.exists() or p.is_symlink():
        b = p.with_name(f"{p.name}.bak-{datetime.now():%Y%m%d%H%M%S}")
        try:
            shutil.copy(p, b, follow_symlinks=False)
        except Exception:
            pass
        return b
    return None


def _windows_launcher() -> tuple[Path, Path]:
    """(agent-here.cmd, venv exe) — Windows는 심링크에 관리자 권한이 필요해
    %LOCALAPPDATA%\\Programs\\agent-here\\agent-here.cmd 래퍼를 쓴다."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return (Path(base) / "Programs" / "agent-here" / "agent-here.cmd",
            Path(sys.executable).parent / "agent-here.exe")


def _path_contains(path_value: str, entry: str, sep: str = ";") -> bool:
    want = entry.rstrip("\\/").lower()
    return any(part.strip().rstrip("\\/").lower() == want
               for part in (path_value or "").split(sep) if part.strip())


def _ensure_windows_user_path(entry: Path) -> str:
    """HKCU 사용자 PATH에 자동 등록 (관리자 불필요, setx 아님)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                current, kind = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                current, kind = "", winreg.REG_EXPAND_SZ
            if _path_contains(current, str(entry)):
                return (f"PATH already registered ({entry}) — "
                        "open a NEW terminal window to use `agent-here`")
            updated = (current.rstrip(";") + ";" + str(entry)) if current else str(entry)
            winreg.SetValueEx(key, "Path", 0, kind, updated)
        try:
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, None)
        except Exception:
            pass
        return (f"PATH registered automatically ({entry}) — "
                "open a NEW terminal window to use `agent-here`")
    except Exception as e:
        return (f"PATH registration skipped: {e} — add {entry} to your "
                "user PATH manually, then open a new terminal window")


def _ensure_posix_path(entry: Path, home: Optional[Path] = None) -> str:
    """~/.local/bin이 PATH에 없으면 셸 rc에 표시된 export 한 줄 추가."""
    if _path_contains(os.environ.get("PATH", ""), str(entry), sep=":"):
        return f"PATH ok ({entry})"
    line = f'export PATH="{entry}:$PATH"  # agent-here-sdk'
    base = home or Path.home()
    touched = []
    for rc_name in (".zshrc", ".bashrc", ".profile"):
        rc = base / rc_name
        try:
            if rc.exists() and "# agent-here-sdk" in rc.read_text(encoding="utf-8"):
                touched.append(rc_name)
            elif rc.exists() or rc_name == ".profile":
                with rc.open("a", encoding="utf-8") as fh:
                    fh.write("\n" + line + "\n")
                touched.append(rc_name)
        except Exception:
            continue
    if touched:
        return (f"PATH registered in {', '.join(touched)} — "
                "open a NEW terminal window to use `agent-here`")
    return f"add {entry} to PATH to use `agent-here` in a new terminal window"


def ensure_cli_link(home: Optional[Path] = None,
                    executable: Optional[str] = None) -> str:
    """Put `agent-here` on PATH: ~/.local/bin symlink on POSIX (옛 pip
    설치본이 있으면 백업 후 교체), Windows는 .cmd 래퍼 + HKCU PATH."""
    if os.name == "nt":
        cmd, target = _windows_launcher()
        try:
            cmd.parent.mkdir(parents=True, exist_ok=True)
            body = f'@"{target}" %*\r\n'
            if cmd.exists() and cmd.read_text(encoding="utf-8") == body:
                return f"cli launcher ok ({cmd})"
            if cmd.exists():
                _backup(cmd)
            cmd.write_text(body, encoding="utf-8", newline="")
        except Exception as e:
            return f"cli launcher skipped: {e} (use full path: {target})"
        return f"cli launcher -> {cmd}; {_ensure_windows_user_path(cmd.parent)}"
    link = (home or Path.home()) / ".local" / "bin" / "agent-here"
    target = Path(executable or sys.executable).parent / "agent-here"
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            if link.is_symlink() and os.readlink(link) == str(target):
                return f"cli link ok ({link})"
            _backup(link)
            link.unlink()
        link.symlink_to(target)
        return f"cli link -> {link}; {_ensure_posix_path(link.parent, home)}"
    except Exception as e:
        return f"cli link skipped: {e} (use full path: {target})"


def install(target: Any = "", *, ask: Any = None,
            is_tty: Optional[bool] = None, choose: bool = False,
            home: Optional[Path] = None,
            env: Optional[Mapping[str, str]] = None) -> dict:
    """agent-game `install`과 같은 원샷: 스킬 설치 + CLI PATH 등록."""
    result = install_skills(target, ask=ask, is_tty=is_tty,
                            choose=choose, home=home, env=env)
    result["cli"] = ensure_cli_link(home=home)
    return result
