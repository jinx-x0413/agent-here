"""agent here SDK — 에이전트 캐릭터의 존재 방식을 정하는 클라이언트."""

from .client import HereClient, HereError, HereUnreachableError
from .endpoints import Endpoints, EndpointsNotConfigured, load_endpoints
from .here import here
from .kinds import (
    AGENT_KINDS,
    LANDMARKS,
    REACTIONS,
    TARGET_TYPES,
    detect_agent_kind,
    normalize_anchor,
    normalize_kind,
    normalize_reaction,
    normalize_target,
)
from .register import embodied_context, react, register, viewer_link, world_context

__version__ = "0.1.0"

__all__ = [
    "here",
    "react",
    "register",
    "viewer_link",
    "world_context",
    "embodied_context",
    "detect_agent_kind",
    "normalize_kind",
    "normalize_reaction",
    "normalize_anchor",
    "normalize_target",
    "AGENT_KINDS",
    "REACTIONS",
    "LANDMARKS",
    "TARGET_TYPES",
    "HereClient",
    "HereError",
    "HereUnreachableError",
    "Endpoints",
    "EndpointsNotConfigured",
    "load_endpoints",
    "__version__",
]
