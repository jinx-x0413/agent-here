"""agent here SDK — 에이전트 캐릭터의 존재 방식을 정하는 클라이언트."""

# node.py가 패키지 초기화 중에 이 값을 읽을 수 있게 import보다 먼저 둔다.
__version__ = "0.7.6"

from .client import HereClient, HereError, HereUnreachableError
from .endpoints import (
    Endpoints, EndpointsNotConfigured, load_endpoints, resolve_run_mode,
)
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
from .node import node_start, node_status, node_stop
from .register import (
    claim_install_identity,
    embodied_context,
    react,
    register,
    viewer_link,
    world_context,
)
from .hostnet import HostNetwork, detect_host_network, is_wsl
from .relay import RelayLink, RelayUnavailable, relay_socket_url
from .sessions import GroupSessionClient, SessionError, network_id
from .transport import (
    AuthenticatedTransport, CredentialManager, HttpTransport,
    InstallIdentityAuth, IslandCaAuth, PeerChannel, SessionPairHmacAuth,
    WebSocketTransport,
)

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
    "node_start",
    "node_status",
    "node_stop",
    "GroupSessionClient",
    "SessionError",
    "AuthenticatedTransport",
    "HttpTransport",
    "CredentialManager",
    "InstallIdentityAuth",
    "IslandCaAuth",
    "SessionPairHmacAuth",
    "WebSocketTransport",
    "HostNetwork",
    "detect_host_network",
    "is_wsl",
    "RelayLink",
    "RelayUnavailable",
    "relay_socket_url",
    "PeerChannel",
    "network_id",
    "HereClient",
    "HereError",
    "HereUnreachableError",
    "Endpoints",
    "EndpointsNotConfigured",
    "load_endpoints",
    "resolve_run_mode",
    "__version__",
]
