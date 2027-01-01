"""엔드포인트 로더 — agent-game-sdk와 같은 패턴.

공식 주소는 코드가 아니라 config.yaml이다.
탐색 순서: AGENT_HERE_CONFIG 환경변수 -> 레포 루트 위로 탐색 -> 번들
-> 상수 폴백. 형식이 깨지면 EndpointsNotConfigured를 던진다.
주소를 바꾸면 endpoints_version도 함께 올려야 한다.

RUN_MODE 전환 (전 레포 공통 규약):
  run(기본) = 배포용 URL (config.yaml의 here_url 그대로,
              island는 here_url origin + /island 프록시 경로)
  dev       = 개발용 URL 강제 (here-mcp http://<dev_host>:8900/mcp,
              island http://<dev_host>:8001 직접). config.yaml에 낡은
              배포 주소가 남아 있어도 dev가 우선한다. dev_host는
              config.yaml 항목으로, 비어 있으면 127.0.0.1이다. 다른
              PC에서 서버 PC의 dev 서버에 붙을 때 서버 PC 내부망
              주소(호스트만)를 적는다. run 모드에서는 무시한다.
결정 우선순위: RUN_MODE 환경변수(일회성 오버라이드)
  > config.yaml의 run_mode > run 기본값.
config.yaml(루트+번들)의 run_mode: run이 정본 기본값이다. 개발 테스트
때는 config.yaml run_mode를 dev로 바꾸거나 RUN_MODE=dev로 한 번만 덮는다.
.env 파일은 읽지 않는다 (서버 레포만 .env를 쓴다).
잘못된 값은 조용히 run으로 떨어지지 않고 명확한 에러로 실패한다.
"""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import urlsplit

# config.yaml(루트+번들)과 같은 값. 주소를 바꾸면 세 곳을 함께 바꾸고
# endpoints_version을 올린다. trycloudflare 주소는 터널 재시작 시 바뀐다.
FALLBACK_HERE_URL = "https://fairly-meter-ext-bright.trycloudflare.com/here/mcp"
FALLBACK_ENDPOINTS_VERSION = "2026-12-13.1"

RUN_MODES = ("run", "dev")
DEFAULT_RUN_MODE = "run"
# dev에서는 origin+/island 파생이 아니라 island를 직접 가리킨다
# (dev island는 프록시 없이 8001에서 직접 서빙한다).
DEV_DEFAULT_HOST = "127.0.0.1"
DEV_HERE_PORT = 8900
DEV_ISLAND_PORT = 8001
DEV_HERE_URL = f"http://{DEV_DEFAULT_HOST}:{DEV_HERE_PORT}/mcp"
DEV_ISLAND_URL = f"http://{DEV_DEFAULT_HOST}:{DEV_ISLAND_PORT}"

_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def normalize_dev_host(value: Optional[str]) -> Optional[str]:
    """config.yaml dev_host를 검증/정규화한다. 빈 값은 None(루프백).

    호스트만 받는다: 스킴/포트/경로가 섞이면 조용히 고치지 않고
    명확한 에러로 실패한다. IPv6는 대괄호 유무 모두 받아 URL용
    대괄호 형태로 정규화한다.
    """
    if value is None:
        return None
    host = value.strip().strip('"').strip("'").strip()
    if not host:
        return None

    def invalid(reason: str) -> EndpointsNotConfigured:
        return EndpointsNotConfigured(
            f"invalid dev_host {value!r} in config.yaml: {reason}. "
            "dev_host takes a host only (no scheme, port, or path), "
            "e.g. the server PC's LAN address; leave it empty for "
            "127.0.0.1")

    if "://" in host:
        raise invalid("scheme is not allowed")
    if any(ch in host for ch in "/\\@#? \t"):
        raise invalid("path/userinfo/whitespace is not allowed")
    if host.startswith("[") or host.endswith("]"):
        inner = host[1:-1] if host.startswith("[") and host.endswith("]") else ""
        try:
            addr = ipaddress.IPv6Address(inner)
        except ValueError:
            raise invalid("bracketed value must be an IPv6 address")
        if addr.is_unspecified:
            raise invalid("unspecified address is not a server address")
        return f"[{addr}]"
    if ":" in host:
        try:
            addr = ipaddress.IPv6Address(host)
        except ValueError:
            raise invalid("port is not allowed")
        if addr.is_unspecified:
            raise invalid("unspecified address is not a server address")
        return f"[{addr}]"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.is_unspecified:
            raise invalid("unspecified address is not a server address")
        return str(addr)
    if not _HOSTNAME_RE.match(host):
        raise invalid("not a valid hostname or IP address")
    return host


def dev_here_url(dev_host: Optional[str] = None) -> str:
    return f"http://{dev_host or DEV_DEFAULT_HOST}:{DEV_HERE_PORT}/mcp"


def dev_island_url(dev_host: Optional[str] = None) -> str:
    return f"http://{dev_host or DEV_DEFAULT_HOST}:{DEV_ISLAND_PORT}"


class EndpointsNotConfigured(RuntimeError):
    """config.yaml이 깨졌거나 필수 값이 없을 때."""


@dataclass(frozen=True)
class Endpoints:
    here_url: str
    endpoints_version: str
    source: str  # env | repo | bundled | fallback
    run_mode: str = DEFAULT_RUN_MODE  # run | dev
    # dev에서만 채워지는 island 직접 베이스. run에서는 None이고
    # island_base_url()이 here_url origin + /island로 파생한다.
    island_url: Optional[str] = None
    # dev에서 실제로 적용된 dev_host(정규화됨). 비어 있었으면 None이고
    # 루프백을 쓴다. run 모드에서는 항상 None(무시).
    dev_host: Optional[str] = None

    def island_base_url(self) -> str:
        """island API 베이스. dev면 직접 주소, run이면 프록시 경로."""
        if self.island_url:
            return self.island_url.rstrip("/")
        parts = urlsplit(self.here_url)
        if not parts.scheme or not parts.netloc:
            raise EndpointsNotConfigured(
                f"cannot derive island base from here_url: {self.here_url!r}"
            )
        return f"{parts.scheme}://{parts.netloc}/island"


def _normalize_run_mode(value: Optional[str], origin: str) -> Optional[str]:
    """빈 값은 미설정(None), 그 외 run/dev가 아니면 명확히 실패."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if normalized not in RUN_MODES:
        raise EndpointsNotConfigured(
            f"invalid RUN_MODE {value!r} from {origin}: "
            f"expected 'run' (deployed URLs) or 'dev' (local URLs)"
        )
    return normalized


def resolve_run_mode(
    config_run_mode: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """RUN_MODE 환경변수 > config.yaml run_mode > run 기본값."""
    environ: Mapping[str, str] = os.environ if env is None else env
    from_env = _normalize_run_mode(
        environ.get("RUN_MODE"), "RUN_MODE environment variable")
    if from_env is not None:
        return from_env
    from_config = _normalize_run_mode(config_run_mode, "config.yaml run_mode")
    if from_config is not None:
        return from_config
    return DEFAULT_RUN_MODE


def _apply_run_mode(
    here_url: str,
    version: str,
    source: str,
    config_run_mode: Optional[str],
    env: Optional[Mapping[str, str]],
    config_dev_host: Optional[str] = None,
) -> Endpoints:
    mode = resolve_run_mode(config_run_mode, env)
    if mode == "dev":
        # config.yaml의 배포 URL보다 dev가 강제 우선한다. dev_host가
        # 있으면 그 호스트(다른 PC의 서버), 없으면 루프백이다.
        dev_host = normalize_dev_host(config_dev_host)
        return Endpoints(
            here_url=dev_here_url(dev_host),
            endpoints_version=version,
            source=source,
            run_mode=mode,
            island_url=dev_island_url(dev_host),
            dev_host=dev_host,
        )
    # run 모드에서는 dev_host를 검증조차 하지 않고 무시한다.
    return Endpoints(
        here_url=here_url,
        endpoints_version=version,
        source=source,
        run_mode=mode,
    )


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


def _load_file(
    path: Path,
    source: str,
    env: Optional[Mapping[str, str]] = None,
) -> Endpoints:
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
    return _apply_run_mode(
        here_url, version, source, data.get("run_mode"), env,
        data.get("dev_host"))


def _find_repo_config(start: Optional[Path] = None) -> Optional[Path]:
    current = (start or Path.cwd()).resolve()
    for parent in [current, *current.parents]:
        candidate = parent / "config.yaml"
        if candidate.is_file():
            return candidate
    return None


def load_endpoints(
    start: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Endpoints:
    environ: Mapping[str, str] = os.environ if env is None else env
    env_path = environ.get("AGENT_HERE_CONFIG")
    if env_path:
        return _load_file(Path(env_path), "env", environ)

    repo_config = _find_repo_config(start)
    if repo_config is not None:
        return _load_file(repo_config, "repo", environ)

    bundled = Path(__file__).resolve().parent / "config.yaml"
    if bundled.is_file():
        return _load_file(bundled, "bundled", environ)

    return _apply_run_mode(
        FALLBACK_HERE_URL, FALLBACK_ENDPOINTS_VERSION, "fallback",
        None, environ)
