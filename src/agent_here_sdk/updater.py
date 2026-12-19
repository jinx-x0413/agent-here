"""Self-update: `agent-here update` (agent-game update와 같은 패턴).

클론한 레포에서 현재 브랜치를 fast-forward로만 끌어온다. 작업 트리가
더럽거나(diverged 포함) fast-forward가 불가능하면 아무것도 바꾸지 않고
멈춘다. 단, 공식 엔드포인트 파일(config.yaml 루트+번들 복사본)만
로컬에서 고쳐둔 경우(로컬 테스트 주소 등)는 그 수정이 공식 주소로
덮어써지는 게 맞으므로 버리고 진행한다. 성공하면 pip 재설치 + 기억된
타깃에 스킬 재복사까지 한다.
`--check`는 fetch만 해서 뒤처진 커밋 수와 버전 차이를 보고한다.

레포 탐색 순서: --repo -> AGENT_HERE_REPO 환경변수 -> 현재 디렉터리
위로 -> 패키지 파일 위로 (src 레이아웃 클론에서 직접 실행한 경우).
pip로만 설치해 클론이 없으면 찾을 수 없으니 한 번은 수동 git pull이
필요하다 (agent-game과 같은 제약).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from .installer import _load_receipt, ensure_cli_link, install_skills

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

# 공식 엔드포인트 파일. 서버 주소가 바뀌면 upstream에서 이 파일들이
# 바뀌고, update가 로컬 수정(로컬 테스트 주소 등)을 버리고 공식
# 주소로 덮어쓴다. 그 외 파일의 로컬 수정은 종전대로 업데이트를 막는다.
ENDPOINT_CONFIG_PATHS = ("config.yaml", "src/agent_here_sdk/config.yaml")
PUBLIC_REPO_URL = "https://github.com/jinx-x0413/agent-here.git"
LEGACY_PUBLIC_REPO_URLS = {
    "https://github.com/jinx-x0413/agent-here-sdk-pub",
    "https://github.com/jinx-x0413/agent-here-sdk-pub.git",
    "git@github.com:jinx-x0413/agent-here-sdk-pub.git",
    "ssh://git@github.com/jinx-x0413/agent-here-sdk-pub.git",
}


class UpdateError(RuntimeError):
    """업데이트를 진행할 수 없을 때 (레포 없음, dirty, diverged 등)."""


def _normalize_public_remote(runner: Runner, repo: Path) -> None:
    """Point clones made before the public repo rename at agent-here."""
    try:
        proc = runner(["git", "remote", "get-url", "origin"], cwd=str(repo),
                      capture_output=True, text=True)
    except Exception:
        return
    if proc.returncode == 0 and (proc.stdout or "").strip() in LEGACY_PUBLIC_REPO_URLS:
        try:
            runner(["git", "remote", "set-url", "origin", PUBLIC_REPO_URL],
                   cwd=str(repo), capture_output=True, text=True)
        except Exception:
            pass


def _looks_like_repo(path: Path) -> bool:
    pyproject = path / "pyproject.toml"
    if not (path / ".git").exists() or not pyproject.is_file():
        return False
    try:
        return 'name = "agent-here-sdk"' in pyproject.read_text(encoding="utf-8")
    except OSError:
        return False


def find_repo(
    explicit: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
    package_file: Optional[Path] = None,
) -> Path:
    env = os.environ if env is None else env
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    elif env.get("AGENT_HERE_REPO"):
        candidates.append(Path(env["AGENT_HERE_REPO"]).expanduser())
    else:
        start = (cwd or Path.cwd()).resolve()
        candidates.extend([start, *start.parents])
        pkg = (package_file or Path(__file__)).resolve()
        candidates.extend(pkg.parents)
    for candidate in candidates:
        if _looks_like_repo(candidate):
            return candidate.resolve()
    raise UpdateError(
        "agent-here-sdk clone not found: run inside the clone, pass "
        "--repo <path>, or set AGENT_HERE_REPO. If you only pip-installed "
        "without a clone, clone/pull once manually first."
    )


def _run(runner: Runner, argv: Sequence[str], cwd: Path) -> str:
    proc = runner(list(argv), cwd=str(cwd), capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise UpdateError(f"{' '.join(argv)} failed: {detail}")
    return (proc.stdout or "").strip()


def _dirty_paths(porcelain: str) -> list[str]:
    """`git status --porcelain` 출력에서 변경 경로 목록을 뽑는다."""
    paths: list[str] = []
    for line in porcelain.splitlines():
        # _run이 전체 출력을 strip하므로 첫 줄의 상태 앞 공백이
        # 사라질 수 있다 (" M path" -> "M path"). 둘 다 받는다.
        match = re.match(r"^[ MADRCU?!]{1,2}\s+(.+)$", line)
        if not match:
            continue
        path = match.group(1).strip().strip('"')
        if " -> " in path:  # rename: 양쪽 다 변경으로 본다
            paths.extend(p.strip().strip('"') for p in path.split(" -> "))
        elif path:
            paths.append(path)
    return paths


def _version_of(pyproject_text: str) -> Optional[str]:
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.M)
    return match.group(1) if match else None


def _endpoints_version_of(config_text: str) -> Optional[str]:
    match = re.search(r'endpoints_version:\s*"?([^"\n]+)"?', config_text)
    return match.group(1).strip() if match else None


def _local_versions(repo: Path) -> dict[str, Optional[str]]:
    try:
        version = _version_of((repo / "pyproject.toml").read_text(encoding="utf-8"))
    except OSError:
        version = None
    try:
        endpoints = _endpoints_version_of(
            (repo / "config.yaml").read_text(encoding="utf-8"))
    except OSError:
        endpoints = None
    return {"version": version, "endpoints_version": endpoints}


def _remote_versions(runner: Runner, repo: Path, ref: str) -> dict[str, Optional[str]]:
    def show(path: str) -> str:
        try:
            return _run(runner, ["git", "show", f"{ref}:{path}"], repo)
        except UpdateError:
            return ""

    return {
        "version": _version_of(show("pyproject.toml")),
        "endpoints_version": _endpoints_version_of(show("config.yaml")),
    }


def update(
    *,
    repo: Optional[str] = None,
    check: bool = False,
    install: bool = True,
    env: Optional[Mapping[str, str]] = None,
    cwd: Optional[Path] = None,
    home: Optional[Path] = None,
    runner: Optional[Runner] = None,
    python: Optional[str] = None,
) -> dict[str, Any]:
    runner = runner or subprocess.run
    root = find_repo(repo, env=env, cwd=cwd)
    _normalize_public_remote(runner, root)

    dirty = _run(runner, ["git", "status", "--porcelain"], root)
    dirty_paths = _dirty_paths(dirty)
    # 공식 엔드포인트 파일의 로컬 수정은 update가 공식 주소로
    # 덮어쓰는 대상이라 막지 않는다. 그 외 파일이 더러우면 종전대로
    # 아무것도 바꾸지 않고 멈춘다.
    local_config = [p for p in dirty_paths if p in ENDPOINT_CONFIG_PATHS]
    blocking = [p for p in dirty_paths if p not in ENDPOINT_CONFIG_PATHS]
    if blocking and not check:
        raise UpdateError(
            "working tree is dirty ("
            + ", ".join(blocking)
            + "); commit/stash local changes first (nothing was changed)"
        )
    branch = _run(runner, ["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    if branch == "HEAD":
        raise UpdateError("detached HEAD; check out a branch first")
    before = _run(runner, ["git", "rev-parse", "HEAD"], root)
    before_versions = _local_versions(root)

    _run(runner, ["git", "fetch", "origin", branch], root)
    remote_ref = f"origin/{branch}"
    remote = _run(runner, ["git", "rev-parse", remote_ref], root)
    behind = int(_run(
        runner, ["git", "rev-list", "--count", f"HEAD..{remote_ref}"], root) or 0)
    ahead = int(_run(
        runner, ["git", "rev-list", "--count", f"{remote_ref}..HEAD"], root) or 0)
    remote_versions = _remote_versions(runner, root, remote_ref)

    result: dict[str, Any] = {
        "repo": str(root),
        "branch": branch,
        "current": before[:12],
        "remote": remote[:12],
        "behind": behind,
        "ahead": ahead,
        "dirty": bool(dirty),
        "local_endpoint_config": local_config,
        "version": before_versions["version"],
        "remote_version": remote_versions["version"],
        "endpoints_version": before_versions["endpoints_version"],
        "remote_endpoints_version": remote_versions["endpoints_version"],
        "update_available": behind > 0,
    }
    if check:
        result["checked_only"] = True
        return result
    if ahead and behind:
        raise UpdateError(
            f"branch diverged (ahead {ahead}, behind {behind}); "
            "reconcile manually (nothing was changed)"
        )

    if local_config:
        # 로컬 테스트 주소 등으로 고쳐둔 공식 엔드포인트 파일을 버린다.
        # diverged 확인 뒤에 버리므로 실패 시 로컬 수정이 사라지지 않는다.
        _run(runner, ["git", "checkout", "HEAD", "--", *local_config], root)
        result["overwritten_local_config"] = local_config
        result["dirty"] = False

    if not behind:
        result["updated"] = False
        result["message"] = (
            "already up to date; local endpoint config restored to official"
            if local_config else "already up to date"
        )
        result["endpoints_version"] = _local_versions(root)["endpoints_version"]
        if not local_config:
            return result
        # 코드가 최신이어도 번들 config 복사본이 설치본에 반영되도록
        # 아래 재설치를 거친다.
    else:
        _run(runner, ["git", "merge", "--ff-only", remote_ref], root)
        after = _run(runner, ["git", "rev-parse", "HEAD"], root)
        result.update({
            "updated": True,
            "current": after[:12],
            "version": _local_versions(root)["version"],
            "endpoints_version": _local_versions(root)["endpoints_version"],
        })

    if install:
        # agent-game과 동일: 클론 .venv에 editable 재설치해야 PATH의
        # agent-here(-> .venv/bin/agent-here)가 새 코드를 본다.
        venv_py = root / ".venv" / ("Scripts/python.exe" if os.name == "nt"
                                     else "bin/python")
        py = python or (str(venv_py) if venv_py.exists() else sys.executable)
        _run(runner, [py, "-m", "pip", "install", "-e", str(root)], root)
        result["cli"] = ensure_cli_link(home=home, executable=py)
        remembered = _load_receipt(home).get("targets")
        target = ",".join(remembered) if remembered else "none"
        result["skill"] = install_skills(target, home=home)
        result["installed"] = True
    return result
