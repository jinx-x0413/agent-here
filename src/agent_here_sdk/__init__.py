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
from .install_identity import ensure_install_identity, load_install_identity
from .register import (
    claim_install_identity,
    embodied_context,
    react,
    register,
    viewer_link,
    world_context,
)

__version__ = "0.4.0"

__all__ = [
    "here",
    "react",
    "register",
    "viewer_link",
    "claim_install_identity",
    "ensure_install_identity",
    "load_install_identity",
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
