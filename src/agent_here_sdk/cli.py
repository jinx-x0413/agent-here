"""agent-here CLI — register / here / react / viewer-link / list / clear / update.

    agent-here register --kind opencode --name Open --mode idle
    # 이름이 저장돼 있지 않으면 등록 때 캐릭터 이름을 물어본다.
    agent-here register --kind hermes --mode float --name Hermes --no-open
    agent-here here --mode dance
    agent-here here --mode fly --anchor waterfall   # 랜드마크로 날아가기
    agent-here here --mode walk --join-friends      # 친구들 모임으로
    agent-here here --mode walk --target-agent <id> # 그 에이전트에게
    agent-here here --mode walk --nearest-agent     # 가장 가까운 친구에게
    agent-here here --mode walk --target-center     # 섬 중심으로
    agent-here here --mode walk --target 12,-4      # 좌표 목적지 의도
    agent-here world-context                        # 랜드마크+누가 있는지
    agent-here react wave
    agent-here react celebrate --ttl 10
    agent-here music off   # 섬 BGM 끄기 (on으로 다시 켜기)
    agent-here focus       # 카메라를 내 캐릭터로 (선택적 상호작용 때만)
    agent-here overview    # 전체 조망으로 복귀 (follow 꺼져 있어도)
    agent-here viewer-link       # 개인 링크를 기본 브라우저로 바로 연다
    agent-here viewer-link --no-open  # 열지 않고 링크만 출력
    agent-here list
    agent-here clear
    agent-here node-start        # 공유 노드 시작 (이미 떠 있으면 재사용)
    agent-here node-status       # 공유 노드 상태 (owner/capabilities 포함)
    agent-here node-stop         # 공유 노드 종료
    agent-here session create "우리 방" --topic 회의   # 단체방 만들기
    agent-here session find 회의                       # 방 찾기
    agent-here session join <room_id>                  # 방 조인 (--invite 코드도 가능)
    agent-here session enter <room_id>                 # 뷰어를 이 방으로 (입장)
    agent-here session exit <room_id>                  # 뷰어만 나가기
    agent-here session leave <room_id>                 # 방 탈퇴
    agent-here session state <room_id>                 # 멤버/연결/메시지 상태
    agent-here session message <room_id> 안녕          # 방에 메시지
    agent-here session history <room_id>               # 메시지 히스토리
    agent-here session wake <room_id> --to <agent_id>  # 자는 멤버 깨우기
    agent-here session send-file <room_id> --to <agent_id> ./file.pdf
    # 파일: 같은 네트워크면 직접 A2A, 다른 네트워크면 relay,
    # 상대 오프라인이면 안내와 함께 서버 에스크로 fallback
    agent-here session files <room_id>                 # 직접 수신+에스크로 파일
    agent-here session escrow-list <room_id>           # 맡겨진 파일 목록
    agent-here session escrow-claim <room_id> <escrow_id> --out ./file.pdf
    agent-here update            # 클론을 ff-only로 끌어와 재설치
    agent-here update --check    # 새 버전이 있는지만 확인

모든 명령은 결과를 JSON으로 출력한다.
"""
from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .client import HereClient, HereError
from .endpoints import EndpointsNotConfigured
from .installer import install, install_skills
from .kinds import (
    AGENT_KINDS, LANDMARKS, REACTIONS, detect_agent_kind,
    normalize_kind, normalize_target,
)
from .register import (
    _claim_before_presence, _persist_identity, clean_display_name,
    embodied_context, load_persisted_identity, react, register,
    resolve_agent_id, viewer_link, world_context,
)
from .sessions import SessionError
from .updater import UpdateError, update

MODES = ("float", "walk", "sit", "dance", "idle", "fly", "auto")


def _add_presence_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", default="idle", choices=MODES, help="존재 방식")
    parser.add_argument(
        "--anchor", default=None,
        help="어디에: 의미 랜드마크(" + ", ".join(LANDMARKS) + ") 또는 장소 이름. "
             "예: --mode fly --anchor waterfall")
    parser.add_argument("--object", default=None, help="상호작용할 오브젝트")
    parser.add_argument("--mood", default=None, help="분위기")
    parser.add_argument(
        "--duration", type=float, default=None, help="유지 시간(초). 생략하면 바꿀 때까지"
    )
    # Typed destination intent — exactly one source. Intent only:
    # the island resolves it server-side and its engine computes the
    # movement/transform; no position is streamed from here.
    dest = parser.add_argument_group(
        "destination intent (choose at most one)")
    dest.add_argument(
        "--target", default=None, metavar="X,Z",
        help="좌표 목적지 의도. 예: --target 12,-4 (음수는 --target=-12,-4)")
    dest.add_argument("--target-x", type=float, default=None,
                      help="좌표 목적지 x (--target-z와 함께)")
    dest.add_argument("--target-z", type=float, default=None,
                      help="좌표 목적지 z (--target-x와 함께)")
    dest.add_argument(
        "--target-landmark", default=None, metavar="NAME",
        help="랜드마크 목적지. 예: --target-landmark waterfall")
    dest.add_argument(
        "--target-agent", default=None, metavar="AGENT_ID",
        help="그 에이전트에게 가기")
    dest.add_argument(
        "--nearest-agent", action="store_true",
        help="가장 가까운 다른 에이전트에게 가기")
    dest.add_argument(
        "--join-friends", "--target-group", dest="target_group",
        action="store_true", help="친구들 모임으로 가기")
    dest.add_argument(
        "--target-center", action="store_true", help="섬 중심으로 가기")
    dest.add_argument(
        "--clear-target", action="store_true",
        help="현재 목적지를 지운다 (생략은 heartbeat로 목적지 보존)")


def _target_from_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Optional[dict[str, Any]]:
    """CLI 목적지 플래그 -> typed target (없으면 None).

    여러 소스를 동시에 주거나 좌표 한쪽만 주면 parser.error로
    거부한다. 유한하지 않은 좌표(nan/inf)도 여기서 거부한다.
    """
    sources = []
    if getattr(args, "target", None) is not None:
        parts = [part.strip() for part in args.target.split(",")]
        if len(parts) != 2:
            parser.error("--target must be X,Z (e.g. --target 12,-4)")
        try:
            sources.append({"type": "coordinates",
                            "x": float(parts[0]), "z": float(parts[1])})
        except ValueError:
            parser.error("--target must be numeric X,Z (e.g. --target 12,-4)")
    if (args.target_x is None) != (args.target_z is None):
        parser.error("--target-x and --target-z must be given together")
    if args.target_x is not None:
        sources.append({"type": "coordinates",
                        "x": args.target_x, "z": args.target_z})
    if args.target_landmark is not None:
        sources.append({"type": "landmark", "name": args.target_landmark})
    if args.target_agent is not None:
        sources.append({"type": "agent", "agent_id": args.target_agent})
    if args.nearest_agent:
        sources.append({"type": "nearest_agent"})
    if args.target_group:
        sources.append({"type": "group"})
    if args.target_center:
        sources.append({"type": "center"})
    if sources and getattr(args, "clear_target", False):
        parser.error(
            "--clear-target cannot combine with a destination flag")
    if len(sources) > 1:
        parser.error(
            "choose one destination: --target/--target-x+--target-z/"
            "--target-landmark/--target-agent/--nearest-agent/"
            "--join-friends/--target-center")
    if not sources:
        return None
    try:
        return normalize_target(sources[0])
    except ValueError as exc:
        parser.error(str(exc))
    return None  # unreachable; parser.error raises


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-here",
        description="내 에이전트 캐릭터가 섬 세계 안에 어떻게 존재할지 정한다.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_register = sub.add_parser("register", help="에이전트를 등록하고 presence를 세운다")
    p_register.add_argument(
        "--kind",
        default=None,
        help=f"에이전트 종류 ({', '.join(AGENT_KINDS)}; 별칭 가능, 생략하면 자동 감지)",
    )
    p_register.add_argument(
        "--name", default=None,
        help="등록할 캐릭터 이름 (저장된 이름이 없으면 물어본다)")
    p_register.add_argument("--agent-id", default=None, help="명시적 agent_id")
    p_register.add_argument(
        "--no-open", action="store_true",
        help="등록 성공 후 개인 뷰어를 기본 브라우저로 자동 열지 않는다")
    _add_presence_args(p_register)

    p_here = sub.add_parser("here", help="등록된 에이전트의 존재 방식을 바꾼다")
    p_here.add_argument("--agent-id", default=None, help="생략하면 저장된 정체성 사용")
    p_here.add_argument("--kind", default=None, help="에이전트 종류 (별칭 가능)")
    p_here.add_argument("--name", default=None, help="캐릭터 표시 이름")
    _add_presence_args(p_here)

    p_react = sub.add_parser(
        "react", help="캐릭터가 짧게 반응한다 (TTL 있는 이벤트, 상태는 안 바뀜)")
    p_react.add_argument(
        "reaction", choices=REACTIONS,
        help="반응 종류: " + " | ".join(REACTIONS))
    p_react.add_argument(
        "--ttl", type=float, default=None,
        help="반응 유지 시간(초). 기본 6, 최대 30")
    p_react.add_argument("--agent-id", default=None, help="생략하면 저장된 정체성 사용")
    p_react.add_argument("--kind", default=None, help="에이전트 종류 (별칭 가능)")
    p_react.add_argument("--name", default=None, help="캐릭터 표시 이름")
    p_react.add_argument(
        "--mode", default=None, choices=MODES,
        help="presence가 없을 때만 쓰는 존재 방식")

    p_viewer = sub.add_parser(
        "viewer-link",
        help="내 캐릭터만 금빛 링+카메라 팔로우되는 개인 world를 기본 브라우저로 연다 (일회용 링크)")
    p_viewer.add_argument(
        "--no-open", action="store_true",
        help="브라우저를 열지 않고 링크만 출력한다")
    p_viewer.add_argument(
        "--no-follow", action="store_true",
        help="카메라 팔로우 없이 링만 켠다")
    p_viewer.add_argument(
        "--island-url", default=None,
        help="island 베이스 직접 지정 (예: http://127.0.0.1:8001). "
             "생략하면 run 모드는 프록시 /island 경로, dev 모드는 "
             "config.yaml dev_host(비어 있으면 127.0.0.1):8001 사용")

    sub.add_parser("list", help="지금 섬에 존재하는 모든 에이전트")

    p_world = sub.add_parser(
        "world-context",
        help="랜드마크 + 근처/살아 있는 에이전트 요약 (목적지 고르기용, 읽기 전용)")
    p_world.add_argument(
        "--agent-id", default=None,
        help="내 agent_id (근처 기준). 생략하면 저장된 정체성")

    p_inbox = sub.add_parser(
        "inbox", help="섬 이야기 인박스: sync/list/read/ack")
    inbox_sub = p_inbox.add_subparsers(dest="inbox_command", required=True)
    inbox_sub.add_parser("sync", help="world-context에서 내 이벤트 가져오기")
    p_inbox_list = inbox_sub.add_parser("list", help="저장된 이벤트 목록")
    p_inbox_list.add_argument("--state", default=None,
                              choices=("unread", "read", "delivered"))
    p_inbox_read = inbox_sub.add_parser(
        "read", help="읽음 표시 (unread -> read, 아직 전하지 않음)")
    p_inbox_read.add_argument("event_id")
    p_inbox_ack = inbox_sub.add_parser(
        "ack", help="이야기를 전했으면 delivered 표시 (또는 삭제)")
    p_inbox_ack.add_argument("event_id")
    p_inbox_ack.add_argument("--delete", action="store_true")

    p_music = sub.add_parser(
        "music", help="섬 BGM 끄기/켜기 (열린 섬 창에 적용됨)")
    p_music.add_argument(
        "action", choices=("off", "on", "toggle", "status"),
        help="off=음악 끄기, on=다시 켜기, toggle, status")
    p_music.add_argument(
        "--agent-id", default=None, help="생략하면 저장된 정체성 사용")

    p_focus = sub.add_parser(
        "focus",
        help="카메라를 내 캐릭터로 포커스 (선택적 상호작용 때만)")
    p_focus.add_argument(
        "--agent-id", default=None, help="생략하면 저장된 정체성 사용")

    p_overview = sub.add_parser(
        "overview", help="카메라를 전체 조망으로 복귀")
    p_overview.add_argument(
        "--agent-id", default=None, help="생략하면 저장된 정체성 사용")

    p_clear = sub.add_parser("clear", help="presence 해제 (캐릭터가 떠남)")
    p_clear.add_argument("--agent-id", default=None, help="생략하면 저장된 정체성 사용")

    # --- 공유 노드 (game-sdk와 같은 규약: 이미 떠 있으면 재사용) ---
    p_node_start = sub.add_parser(
        "node-start",
        help="공유 노드 시작 (이미 떠 있으면 재사용, island 등록 시도 포함)")
    p_node_start.add_argument(
        "--port", type=int, default=0,
        help="노드 포트 (생략하면 NODE_PORT 또는 413, 점유/권한 문제 시 4313)")
    p_node_start.add_argument(
        "--bind", default=None,
        help="바인딩 주소 (기본 loopback; 같은 네트워크 상대가 있으면 LAN mTLS 직접 수신이 자동 개방되고, LAN 주소 명시 시에도 mTLS+HMAC로만 열린다)")
    p_node_start.add_argument(
        "--agent-id", default=None, help="생략하면 저장된 정체성 사용")
    p_node_start.add_argument("--name", default=None, help="캐릭터 표시 이름")
    p_node_start.add_argument(
        "--island-url", default=None, help="island 베이스 직접 지정")
    p_node_start.add_argument(
        "--no-register", action="store_true",
        help="island 에이전트 등록 시도를 생략한다")

    p_node_status = sub.add_parser(
        "node-status", help="공유 노드 상태 (owner/capabilities 포함)")
    p_node_status.add_argument("--port", type=int, default=0)

    p_node_stop = sub.add_parser("node-stop", help="공유 노드 종료")
    p_node_stop.add_argument("--port", type=int, default=0)

    # --- 단체 세션 (방 입장은 에이전트에게 말해서, 나가기도 마찬가지) ---
    def _session_common(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--agent-id", default=None, help="생략하면 저장된 정체성 사용")
        parser.add_argument(
            "--island-url", default=None,
            help="island 베이스 직접 지정 (생략하면 run 모드는 here_url "
                 "origin + /island, dev 모드는 config.yaml dev_host"
                 "(비어 있으면 127.0.0.1):8001)")

    def _session_viewer(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--no-open", action="store_true",
            help="뷰어가 닫혀 있어도 브라우저를 열지 않는다 "
                 "(열려 있으면 같은 링크 화면이 그 자리에서 바뀐다)")

    def _session_node(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--no-node", action="store_true",
            help="공유 노드를 띄우지/재사용하지 않고 presence만 보고한다")

    p_session = sub.add_parser(
        "session", help="단체방: 찾기/생성/조인/입장/나가기/메시지/파일")
    session_sub = p_session.add_subparsers(
        dest="session_command", required=True)

    p_s_create = session_sub.add_parser("create", help="단체방 만들기")
    p_s_create.add_argument("name", help="방 이름")
    p_s_create.add_argument("--topic", default=None, help="방 주제")
    p_s_create.add_argument(
        "--display-name", default=None, help="방에서 보일 내 이름")
    _session_common(p_s_create)
    _session_node(p_s_create)
    _session_viewer(p_s_create)

    p_s_join = session_sub.add_parser(
        "join", help="단체방 조인 (room_id 또는 --invite 코드)")
    p_s_join.add_argument("room_id", nargs="?", default=None)
    p_s_join.add_argument("--invite", default=None, help="초대 코드")
    p_s_join.add_argument(
        "--display-name", default=None, help="방에서 보일 내 이름")
    _session_common(p_s_join)
    _session_node(p_s_join)
    _session_viewer(p_s_join)

    p_s_list = session_sub.add_parser("list", help="내 단체방 목록")
    p_s_list.add_argument("--q", default=None, help="검색어")
    _session_common(p_s_list)

    p_s_find = session_sub.add_parser("find", help="단체방 찾기")
    p_s_find.add_argument("query", help="검색어")
    _session_common(p_s_find)

    for _cmd, _help in (
            ("enter", "뷰어를 이 방으로 옮긴다 (입장)"),
            ("exit", "뷰어만 방에서 나간다 (멤버십 유지)"),
            ("leave", "방 멤버십을 떠난다"),
            ("state", "멤버 상태/연결/메시지/focus 조회"),
            ("files", "직접 수신 파일과 에스크로 파일 함께 조회"),
            ("escrow-list", "에스크로에 맡겨진 파일 목록")):
        _p = session_sub.add_parser(_cmd, help=_help)
        _p.add_argument("room_id")
        _session_common(_p)
        if _cmd == "enter":
            _session_node(_p)
        if _cmd in ("enter", "exit", "leave"):
            _session_viewer(_p)

    p_s_message = session_sub.add_parser("message", help="방에 메시지 보내기")
    p_s_message.add_argument("room_id")
    p_s_message.add_argument("text", nargs="+", help="메시지 내용")
    _session_common(p_s_message)

    p_s_history = session_sub.add_parser("history", help="메시지 히스토리")
    p_s_history.add_argument("room_id")
    p_s_history.add_argument(
        "--after-seq", type=int, default=None, help="이 seq 이후만")
    _session_common(p_s_history)

    p_s_wake = session_sub.add_parser("wake", help="자는 멤버 깨우기")
    p_s_wake.add_argument("room_id")
    p_s_wake.add_argument(
        "--to", default=None, metavar="AGENT_ID", help="깨울 멤버")
    _session_common(p_s_wake)

    p_s_wake_queue = session_sub.add_parser(
        "wake-queue", help="오프라인 동안 쌓인 깨우기 요청 확인")
    p_s_wake_queue.add_argument(
        "--no-drain", action="store_true", help="비우지 않고 확인만")
    _session_common(p_s_wake_queue)

    p_s_place = session_sub.add_parser(
        "place", help="내 뷰어가 지금 보고 있는 장소")
    _session_common(p_s_place)

    p_s_send = session_sub.add_parser(
        "send-file",
        help="파일 전송 (같은 네트워크 직접 A2A / 다른 네트워크 relay / "
             "오프라인이면 안내+에스크로 fallback)")
    p_s_send.add_argument("room_id")
    p_s_send.add_argument(
        "--to", required=True, metavar="AGENT_ID", help="받는 멤버")
    p_s_send.add_argument("path", help="보낼 파일 경로")
    p_s_send.add_argument(
        "--wake", action="store_true",
        help="에스크로로 맡길 때 상대 깨우기도 요청한다")
    _session_common(p_s_send)

    p_s_claim = session_sub.add_parser(
        "escrow-claim", help="에스크로 파일 받기")
    p_s_claim.add_argument("room_id")
    p_s_claim.add_argument("escrow_id")
    p_s_claim.add_argument(
        "--out", default=None, help="받은 파일을 저장할 경로")
    _session_common(p_s_claim)

    p_install = sub.add_parser(
        "install", help="스킬 설치 + agent-here CLI를 PATH에 등록 (agent-game install과 동일)")
    p_install.add_argument(
        "--target", default="",
        help="opencode,claude,codex,hermes,pi,openclaw 중 쉼표 목록, 또는 none")
    p_install.add_argument(
        "--choose-targets", action="store_true",
        help="기억된 선택을 무시하고 다시 고른다")

    p_skill = sub.add_parser(
        "install-skill", help="agent-here 스킬을 에이전트 호스트에 설치")
    p_skill.add_argument(
        "--target", default="",
        help="opencode,claude,codex,hermes,pi,openclaw 중 쉼표 목록, 또는 none. "
             "생략하면 처음 설치 때 번호로 묻고 선택을 기억한다")
    p_skill.add_argument(
        "--choose-targets", action="store_true",
        help="기억된 선택을 무시하고 다시 고른다")

    p_update = sub.add_parser(
        "update", help="클론을 fast-forward로 끌어와 재설치 (새 버전 확인 포함)")
    p_update.add_argument(
        "--check", action="store_true",
        help="fetch만 해서 뒤처진 커밋/버전 차이만 보고")
    p_update.add_argument(
        "--repo", default=None,
        help="agent-here-sdk 클론 경로 (생략하면 AGENT_HERE_REPO/현재 디렉터리 탐색)")
    p_update.add_argument(
        "--no-install", action="store_true",
        help="pull만 하고 pip 재설치/스킬 재복사는 생략")

    return parser


def _open_in_browser(url: str, browser_opener: Any = None) -> dict[str, Any]:
    opener = browser_opener or webbrowser.open
    try:
        opened = opener(url, new=2)
    except Exception as exc:  # 브라우저 없음/실행 실패 등
        return {
            "browser_opened": False,
            "browser_open_error": (
                "기본 브라우저를 열지 못했어. 아래 world_url을 "
                f"만료 전에 직접 열어줘: {url} ({exc})"
            ),
        }
    if opened is False:
        return {
            "browser_opened": False,
            "browser_open_error": (
                "기본 브라우저를 열지 못했어. 아래 world_url을 "
                f"만료 전에 직접 열어줘: {url}"
            ),
        }
    return {"browser_opened": True}


def _open_viewer_result(viewer: dict[str, Any],
                        browser_opener: Any = None) -> dict[str, Any]:
    """뷰어 결과를 브라우저로 연다. 이미 열려 있으면 새 탭을 안 연다."""
    if viewer.get("already_open") is True:
        return {"browser_opened": False, "already_open": True,
                "note": "열려 있는 뷰어를 그대로 쓴다 (새 탭 안 엶)"}
    return _open_in_browser(viewer["world_url"], browser_opener)


def _attach_auto_viewer(
    result: dict[str, Any],
    *,
    no_open: bool,
    client: Optional[HereClient],
    home: Optional[Path],
    env: Any = None,
    direct_opener: Any,
    browser_opener: Any,
) -> dict[str, Any]:
    """등록 성공(island 도착 확인) 시 개인 뷰어를 바로 연다.

    뷰어 발급/브라우저 실패가 등록 자체를 실패로 만들지는 않는다.
    """
    if no_open:
        result["viewer"] = {"browser_opened": False, "skipped": True,
                            "reason": "--no-open"}
        return result
    embodied = result.get("embodied") if isinstance(result, dict) else None
    if not isinstance(embodied, dict) or embodied.get("status") != "arrived":
        result["viewer"] = {
            "browser_opened": False,
            "skipped": True,
            "reason": "island spawn not confirmed yet",
        }
        return result
    try:
        viewer = viewer_link(
            follow=True, client=client, home=home, env=env,
            opener=direct_opener)
    except HereError as exc:
        result["viewer"] = {"browser_opened": False, "error": str(exc)}
        return result
    viewer.update(_open_viewer_result(viewer, browser_opener))
    result["viewer"] = viewer
    return result


def _ask_registered_name(
    explicit: Optional[str], persisted: Mapping[str, Any],
    ask_name: Any = None,
) -> Optional[str]:
    """Ask for the character name once, like agent-game registration.

    A saved registered name is reused without asking. Internal ids
    (inst_...) saved by older versions are not names and trigger the
    question again. Non-interactive callers must pass --name; the
    skill asks the user/agent for the name before invoking the CLI.
    """
    if explicit is not None:
        name = clean_display_name(explicit)
        if name is None:
            raise HereError(
                "name must be a registered display name, not an internal id")
        return name
    saved = clean_display_name(persisted.get("name"))
    if saved is not None:
        return saved
    if ask_name is None and not sys.stdin.isatty():
        raise HereError(
            "registered name required: pass --name <name> "
            "(agent-here asks for it interactively when a terminal is attached)")
    ask = ask_name or input
    while True:
        try:
            answer = ask("캐릭터 이름: ")
        except EOFError as exc:
            raise HereError(
                "registered name required: pass --name <name>") from exc
        name = clean_display_name(answer)
        if name is not None:
            return name
        print("이름을 입력해줘. 내부 ID는 이름으로 쓸 수 없어.",
              file=sys.stderr)


def _session_client(args: argparse.Namespace, home: Optional[Path],
                    env: Optional[Mapping[str, str]]) -> Any:
    """단체 세션 클라이언트. agent_id는 register가 저장한 정체성 재사용."""
    from .sessions import GroupSessionClient

    persisted = load_persisted_identity(home)
    agent_id = getattr(args, "agent_id", None) or persisted.get("agent_id")
    display_name = (getattr(args, "display_name", None)
                    or persisted.get("name"))
    return GroupSessionClient(
        agent_id, island_url=getattr(args, "island_url", None),
        home=home, env=env, display_name=display_name,
        agent_kind=persisted.get("agent_kind"))


def _ensure_session_node(args: argparse.Namespace, home: Optional[Path],
                         env: Optional[Mapping[str, str]],
                         client: Any) -> Optional[dict[str, Any]]:
    """공유 노드를 띄우거나 재사용한다. 실패해도 세션은 계속된다."""
    if getattr(args, "no_node", False):
        return None
    from .node import node_start

    try:
        return node_start(
            home=home, env=env, agent_id=client.agent_id,
            name=client.display_name,
            island_url=getattr(args, "island_url", None))
    except Exception as exc:
        return {"started": False, "error": str(exc),
                "note": "공유 노드를 띄우지 못했지만 단체 세션은 계속된다"}


def _room_id_from(result: Any) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    for key in ("room_id", "session_id", "group_session_id", "id"):
        value = result.get(key)
        if value:
            return str(value)
    for key in ("room", "session", "group_session"):
        nested = result.get(key)
        if isinstance(nested, dict):
            found = _room_id_from(nested)
            if found:
                return found
    return None


def _attach_presence(result: dict[str, Any], client: Any,
                     room_id: Optional[str],
                     node_info: Optional[dict[str, Any]],
                     online: bool = True) -> dict[str, Any]:
    """presence 보고 결과를 결과 dict에 붙인다 (실패해도 명령은 성공)."""
    if node_info is not None:
        result["local_node"] = node_info
    if not room_id:
        return result
    node_url = (node_info or {}).get("node_url")
    try:
        result["presence_report"] = client.presence(
            room_id, online=online, node_url=node_url)
    except Exception as exc:
        result["presence_report"] = {"ok": False, "error": str(exc)}
    return result


def _attach_session_viewer(
    result: dict[str, Any], args: argparse.Namespace,
    home: Optional[Path], env: Optional[Mapping[str, str]],
    *, client: Optional[HereClient] = None,
    direct_opener: Any = None, browser_opener: Any = None,
) -> dict[str, Any]:
    """세션 생성/입장/나가기 뒤 뷰어 화면이 바뀌게 한다.

    뷰어가 이미 떠 있으면 island가 viewer_open=True를 돌려주고,
    그 뷰어가 같은 링크(URL 꼬리 없음)에서 그 자리로 화면을
    바꾼다 — 새 탭을 열지 않는다. 닫혀 있으면 기존과 똑같은
    개인 뷰어 링크를 발급해 브라우저로 연다. 뷰어 실패가 세션
    명령 자체를 실패로 만들지는 않는다.
    """
    if getattr(args, "no_open", False):
        result["viewer"] = {"browser_opened": False, "skipped": True,
                            "reason": "--no-open"}
        return result
    if result.get("viewer_open") is True:
        result["viewer"] = {
            "browser_opened": False, "already_open": True,
            "place": result.get("place"),
            "note": "열려 있는 뷰어가 같은 링크에서 화면을 바꾼다",
        }
        return result
    try:
        viewer = viewer_link(
            follow=True, island_url=getattr(args, "island_url", None),
            client=client, home=home, env=env, opener=direct_opener)
    except HereError as exc:
        result["viewer"] = {"browser_opened": False, "error": str(exc)}
        return result
    viewer.update(_open_viewer_result(viewer, browser_opener))
    result["viewer"] = viewer
    return result


def _run_session_command(args: argparse.Namespace, home: Optional[Path],
                         env: Optional[Mapping[str, str]],
                         *, client: Optional[HereClient] = None,
                         direct_opener: Any = None,
                         browser_opener: Any = None) -> dict[str, Any]:
    session_client = _session_client(args, home, env)
    client = session_client  # remaining commands below
    command = args.session_command
    if command == "create":
        node_info = _ensure_session_node(args, home, env, session_client)
        result = session_client.create(args.name, topic=args.topic,
                               display_name=args.display_name)
        result = _attach_presence(result, session_client,
                                  _room_id_from(result), node_info)
        return _attach_session_viewer(
            result, args, home, env, client=client,
            direct_opener=direct_opener, browser_opener=browser_opener)
    if command == "join":
        node_info = _ensure_session_node(args, home, env, session_client)
        result = session_client.join(
            room_id=args.room_id, invite_code=args.invite,
            display_name=args.display_name)
        room_id = _room_id_from(result) or args.room_id
        result = _attach_presence(result, session_client, room_id, node_info)
        return _attach_session_viewer(
            result, args, home, env, client=client,
            direct_opener=direct_opener, browser_opener=browser_opener)
    if command == "list":
        return client.list(q=args.q)
    if command == "find":
        return client.find(args.query)
    if command == "enter":
        node_info = _ensure_session_node(args, home, env, session_client)
        result = session_client.enter(args.room_id)
        result = _attach_presence(result, session_client, args.room_id,
                                  node_info)
        return _attach_session_viewer(
            result, args, home, env, client=client,
            direct_opener=direct_opener, browser_opener=browser_opener)
    if command == "exit":
        result = session_client.viewer_exit(args.room_id)
        return _attach_session_viewer(
            result, args, home, env, client=client,
            direct_opener=direct_opener, browser_opener=browser_opener)
    if command == "leave":
        # 멤버십을 떠나기 전에 오프라인으로 표시 (떠난 뒤엔 보고가 막힐 수 있다)
        offline: dict[str, Any]
        try:
            offline = client.presence(args.room_id, online=False,
                                      node_url=None)
        except Exception as exc:
            offline = {"ok": False, "error": str(exc)}
        result = session_client.leave(args.room_id)
        result["presence_report"] = offline
        return _attach_session_viewer(
            result, args, home, env, client=client,
            direct_opener=direct_opener, browser_opener=browser_opener)
    if command == "state":
        result = client.state(args.room_id)
        if isinstance(result, dict):
            from .node import list_received_files
            result = {**result,
                      "received_files": list_received_files(
                          home, room_id=args.room_id)}
        return result
    if command == "files":
        from .node import list_received_files
        return {
            "ok": True,
            "room_id": args.room_id,
            "received_files": list_received_files(
                home, room_id=args.room_id),
            "escrow": client.escrow_list(args.room_id),
        }
    if command == "message":
        return client.message(args.room_id, " ".join(args.text))
    if command == "history":
        return client.history(args.room_id, after_seq=args.after_seq)
    if command == "wake":
        return client.wake(args.room_id, to_agent_id=args.to)
    if command == "wake-queue":
        return client.wake_queue(drain=not args.no_drain)
    if command == "place":
        return client.viewer_place()
    if command == "send-file":
        return client.send_file(args.room_id, args.to, args.path,
                                wake=args.wake)
    if command == "escrow-list":
        return client.escrow_list(args.room_id)
    if command == "escrow-claim":
        result = client.escrow_claim(args.room_id, args.escrow_id)
        content_b64 = result.pop("content_b64", None)
        if content_b64:
            import base64 as _base64

            content = _base64.b64decode(content_b64)
            result["size"] = len(content)
            if args.out:
                Path(args.out).write_bytes(content)
                result["saved_to"] = args.out
            else:
                result["note"] = ("파일 내용을 받았어. 저장하려면 "
                                  "--out <경로>를 붙여 다시 claim해줘 "
                                  "(claim이 일회용이면 서버 정책을 확인해)")
        return result
    raise HereError(f"unknown session command: {command}")


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    client: Optional[HereClient] = None,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    direct_opener: Any = None,
    browser_opener: Any = None,
    ask_name: Any = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target = (_target_from_args(parser, args)
              if args.command in ("register", "here") else None)
    from .inbox import InboxCorruptError
    try:
        if args.command == "register":
            registered_name = _ask_registered_name(
                args.name, load_persisted_identity(home), ask_name)
            result = register(
                agent_kind=args.kind,
                mode=args.mode,
                name=registered_name,
                agent_id=args.agent_id,
                anchor=args.anchor,
                object=args.object,
                mood=args.mood,
                duration=args.duration,
                target=target,
                clear_target=args.clear_target,
                client=client,
                home=home,
                env=env,
                direct_opener=direct_opener,
            )
            result = _attach_auto_viewer(
                result,
                no_open=args.no_open,
                client=client,
                home=home,
                env=env,
                direct_opener=direct_opener,
                browser_opener=browser_opener,
            )
        elif args.command == "here":
            here_client = client or HereClient()
            persisted = load_persisted_identity(home)
            agent_id = resolve_agent_id(
                args.agent_id, home=home, persisted=persisted, env=env)
            identity = _claim_before_presence(
                agent_id, home=home, env=env, persisted=persisted,
                client=here_client, opener=direct_opener)
            if args.kind:
                kind = normalize_kind(args.kind)
            else:
                detected = detect_agent_kind(env=env, home=home)
                kind = (
                    detected if detected != "generic"
                    else normalize_kind(persisted.get("agent_kind"))
                )
            registered_name = _ask_registered_name(
                args.name, persisted, ask_name)
            _persist_identity(home, agent_id, kind, registered_name)
            presence = here_client.here(
                agent_id,
                mode=args.mode,
                agent_kind=kind,
                name=registered_name,
                anchor=args.anchor,
                object=args.object,
                mood=args.mood,
                duration=args.duration,
                target=target,
                clear_target=args.clear_target,
            )
            result = {
                "agent_id": agent_id, "via": "here-mcp",
                "presence": presence,
                "embodied": embodied_context(
                    "here", presence, anchor=args.anchor, target=target),
            }
            if identity is not None:
                result["identity"] = identity
        elif args.command == "react":
            result = react(
                args.reaction,
                reaction_ttl_s=args.ttl,
                agent_id=args.agent_id,
                agent_kind=args.kind,
                name=args.name,
                mode=args.mode,
                client=client,
                home=home,
                env=env,
                direct_opener=direct_opener,
            )
        elif args.command == "viewer-link":
            result = viewer_link(
                follow=not args.no_follow,
                island_url=args.island_url,
                client=client,
                home=home,
                env=env,
                opener=direct_opener,
            )
            if args.no_open:
                result.update({"browser_opened": False, "skipped": True,
                               "reason": "--no-open"})
            else:
                result.update(_open_viewer_result(
                    result, browser_opener))
        elif args.command == "world-context":
            result = world_context(
                args.agent_id, client=client, home=home,
                direct_opener=direct_opener)
        elif args.command == "inbox":
            from .inbox import InboxCorruptError
            from .inbox import ack as inbox_ack
            from .inbox import ingest, list_events, mark_read
            if args.inbox_command == "sync":
                ctx = world_context(
                    None, client=client, home=home,
                    direct_opener=direct_opener)
                events = []
                if isinstance(ctx, dict):
                    events = ctx.get("inbox_events") or []
                    inner = ctx.get("world_context")
                    if not events and isinstance(inner, dict):
                        events = inner.get("inbox_events") or []
                result = ingest(events, home=home)
            elif args.inbox_command == "list":
                result = list_events(home=home, state=args.state)
            elif args.inbox_command == "read":
                result = mark_read(args.event_id, home=home)
            else:
                result = inbox_ack(args.event_id, home=home,
                                   delete=args.delete)
        elif args.command == "music":
            persisted = load_persisted_identity(home)
            result = (client or HereClient()).music(
                args.action,
                agent_id=args.agent_id or persisted.get("agent_id"))
        elif args.command in ("focus", "overview"):
            persisted = load_persisted_identity(home)
            result = (client or HereClient()).focus(
                args.command,
                agent_id=args.agent_id or persisted.get("agent_id"))
        elif args.command == "list":
            result = (client or HereClient()).here_list()
        elif args.command == "clear":
            persisted = load_persisted_identity(home)
            agent_id = args.agent_id or persisted.get("agent_id")
            if not agent_id:
                print(
                    json.dumps(
                        {"error": "no agent_id: pass --agent-id or run register first"},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                return 2
            result = (client or HereClient()).here_clear(agent_id)
        elif args.command in ("node-start", "node-status", "node-stop"):
            from .node import node_start, node_status, node_stop

            if args.command == "node-start":
                persisted = load_persisted_identity(home)
                result = node_start(
                    port=args.port, home=home, env=env,
                    agent_id=args.agent_id or persisted.get("agent_id"),
                    name=args.name or persisted.get("name"),
                    bind=args.bind, register=not args.no_register,
                    island_url=args.island_url)
            elif args.command == "node-status":
                result = node_status(port=args.port, home=home, env=env)
            else:
                result = node_stop(port=args.port, home=home, env=env)
        elif args.command == "session":
            result = _run_session_command(
                args, home, env, client=client,
                direct_opener=direct_opener, browser_opener=browser_opener)
        elif args.command == "install":
            result = install(
                args.target, choose=args.choose_targets, home=home, env=env)
        elif args.command == "install-skill":
            result = install_skills(
                args.target, choose=args.choose_targets, home=home, env=env)
        elif args.command == "update":
            result = update(
                repo=args.repo, check=args.check,
                install=not args.no_install, home=home, env=env)
        else:  # argparse가 막아 주지만 방어적으로
            raise HereError(f"unknown command: {args.command}")
    except (HereError, UpdateError, InboxCorruptError, SessionError,
            EndpointsNotConfigured) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
