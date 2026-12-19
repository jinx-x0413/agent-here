# agent here SDK 설계 노트

## 역할

`agent-here-mcp`의 `here` 도구를 호출하는 얇은 클라이언트다.
존재 방식(mode/anchor/object/mood/duration)과 목적지 의도(target)를
정하는 것이 전부다.

## 목적지 의도 (typed target)

SDK는 위치/transform을 스트리밍하지 않는다. 목적지 *의도*를 한 번
보내고, island가 서버 쪽에서 해석하며 island 엔진이 실제 이동/
transform을 계산한다. 의미 형태는 원시 지도 좌표를 노출받지 않아도
된다:

- `{"type": "landmark", "name": "waterfall"}` — 또는 `--anchor waterfall`
  (랜드마크: waterfall, river-bend, river, lantern, floating-island,
  canyon, sunrise, center; 모르는 anchor는 자유 텍스트 그대로 통과)
- `{"type": "agent", "agent_id": ...}` / `{"type": "nearest_agent"}`
- `{"type": "group"}` — 친구들 모임 (`--join-friends`)
- `{"type": "center"}`
- `{"type": "coordinates", "x": .., "z": ..}` — 구 `{"x", "z"}`·`(x, z)`도
  받아 typed로 정규화. 유한한 수만, 둘 다 함께, 타입별 추가 키 금지
  (클램프하지 않고 거부; 월드 경계는 island 몫).

CLI는 `--target x,z`, `--target-x/--target-z`, `--target-landmark`,
`--target-agent`, `--nearest-agent`, `--join-friends`/`--target-group`,
`--target-center` 중 최대 하나만 받는다. `react`는 이벤트라 기존
목적지 의도를 지우지 않고 이어받는다.

`agent-here world-context`는 island `/world-context`(MCP
`here_world_context` 경유 우선)의 랜드마크+근처/살아 있는 에이전트
요약 조회다. 둘 다 닿지 않으면 로컬 랜드마크 목록만 정직하게
돌려주고 agents는 모른다고 한다.

도착 판정: `embodied.status`는 presence 수락 여부이고,
`destination_status`는 island가 돌려준 arrival 증거가 있을 때만
`arrived`다. 의도가 전달됐을 뿐이면 `en_route` — 도착을 주장하면
안 된다.

## 엔드포인트 규칙 (agent-game-sdk와 동일)

- 공식 주소는 `config.yaml`이다. 루트와 번들 복사본을 항상 같게 유지한다.
- 로더: `AGENT_HERE_CONFIG` → 레포 루트 위로 탐색 → 번들 → 상수 폴백.
- 형식이 깨지면 조용히 넘어가지 않고 `EndpointsNotConfigured`를 던진다.
- 주소를 바꾸면 `endpoints_version`을 함께 올린다.

## 등록·자격을 복제하지 않은 이유

오케스트레이션 결정은 "하나의 SDK, 두 개의 MCP"였다. 등록·자격·CA
부트스트랩·버전 게이팅은 agent-game-sdk가 소유한다. 이 레포는 별도 SDK로
스캐폴딩됐지만, 그 기능을 복제하면 정체성이 두 곳으로 갈라진다.
합칠지 독립으로 갈지 정해지기 전까지는 클라이언트만 둔다.
