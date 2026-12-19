"""엔드포인트 로더 — agent-game-sdk와 같은 패턴.

공식 주소는 코드가 아니라 config.yaml이다.
탐색 순서: AGENT_HERE_CONFIG 환경변수 -> 레포 루트 위로 탐색 -> 번들
-> 상수 폴백. 형식이 깨지면 EndpointsNotConfigured를 던진다.
주소를 바꾸면 endpoints_version도 함께 올려야 한다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# config.yaml(루트+번들)과 같은 값. 주소를 바꾸면 세 곳을 함께 바꾸고
# endpoints_version을 올린다. trycloudflare 주소는 터널 재시작 시 바뀐다.
FALLBACK_HERE_URL = "https://fairly-meter-ext-bright.trycloudflare.com/here/mcp"
FALLBACK_ENDPOINTS_VERSION = "2026-12-13.1"


class EndpointsNotConfigured(RuntimeError):
    """config.yaml이 깨졌거나 필수 값이 없을 때."""


@dataclass(frozen=True)
class Endpoints:
    here_url: str
    endpoints_version: str
    source: str  # env | repo | bundled | fallback


def _parse_simple_yaml(text: str) -> dict[str, str]:
    """key: "value" 형태의 평평한 YAML만 읽는다 (의존성 없이)."""
    data: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise EndpointsNotConfigured(f"malformed config line: {line!r}")
        key, _, value = line.partition(":")
        value = value.strip().strip('"').strip("'")
        # 인라인 주석 제거 (따옴표 안 #는 이 단순 파서에서 다루지 않는다)
        if " #" in value:
            value = value.split(" #", 1)[0].strip()
        data[key.strip()] = value
    return data


def _load_file(path: Path, source: str) -> Endpoints:
    try:
        data = _parse_simple_yaml(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EndpointsNotConfigured(f"cannot read config: {path}") from exc
    here_url = data.get("here_url", "").strip()
    version = data.get("endpoints_version", "").strip()
    if not here_url or not version:
        raise EndpointsNotConfigured(
            f"config {path} must set here_url and endpoints_version"
        )
    if not here_url.startswith(("https://", "http://")):
        raise EndpointsNotConfigured(f"here_url must be http(s): {here_url!r}")
    return Endpoints(here_url=here_url, endpoints_version=version, source=source)


def _find_repo_config(start: Optional[Path] = None) -> Optional[Path]:
    current = (start or Path.cwd()).resolve()
    for parent in [current, *current.parents]:
        candidate = parent / "config.yaml"
        if candidate.is_file():
            return candidate
    return None


def load_endpoints(start: Optional[Path] = None) -> Endpoints:
    env_path = os.environ.get("AGENT_HERE_CONFIG")
    if env_path:
        return _load_file(Path(env_path), "env")

    repo_config = _find_repo_config(start)
    if repo_config is not None:
        return _load_file(repo_config, "repo")

    bundled = Path(__file__).resolve().parent / "config.yaml"
    if bundled.is_file():
        return _load_file(bundled, "bundled")

    return Endpoints(
        here_url=FALLBACK_HERE_URL,
        endpoints_version=FALLBACK_ENDPOINTS_VERSION,
        source="fallback",
    )
