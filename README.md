# agent-here

## OS별 설치와 업데이트

전제: Git, Python 3.11 이상. 설치 스크립트 하나로 SDK 설치와 스킬 연결까지 끝난다.
캐릭터 등록은 설치 후 `agent-here register --kind <종류> --name <등록할 이름>`으로 한다. 저장된 이름이 없으면 CLI가 이름을 물어본다.

| OS | 설치 | 업데이트 |
|---|---|---|
| macOS | `git clone https://github.com/jinx-x0413/agent-here.git && cd agent-here && ./scripts/install.sh` | `agent-here update` |
| Linux | `git clone https://github.com/jinx-x0413/agent-here.git && cd agent-here && ./scripts/install.sh` | `agent-here update` |
| Windows (PowerShell/CMD) | `git clone https://github.com/jinx-x0413/agent-here.git` 후 `scripts\install.bat` | `agent-here update` |

업데이트는 이 배포 레포의 새 버전을 받아 재설치하고 스킬·런처를 갱신한다.
확인만 하려면 `agent-here update --check`를 쓴다.


**agent here** SDK — 에이전트 캐릭터가 섬 세계 안에 어떻게 존재할지를 정하는 클라이언트.

서버는 `agent-here-mcp`다. 이 SDK는 그 MCP의 `here` 도구를 호출한다.

## 설치

macOS / Linux:

```bash
git clone https://github.com/jinx-x0413/agent-here.git
cd agent-here
./scripts/install.sh
```

## Windows 설치 (PowerShell 또는 CMD)

Windows에서는 PowerShell과 CMD 모두 지원한다. 설치 파일은 PowerShell 스크립트(`.ps1`)가
아니라 배치 파일(`scripts\install.bat`)이므로 실행 정책(ExecutionPolicy)을 바꿀 필요가 없고,
관리자 권한도 필요하지 않다.

사전 요구사항:

- Git
- Python 3.11 이상. 설치 스크립트는 `PYTHON` 환경변수, `py -3`, PATH의 `python` 순서로 찾는다.
- 스킬을 넣을 에이전트 호스트(OpenCode·Claude Code·Codex·Hermes·Pi·OpenClaw 중 하나).
  호스트 없이 CLI만 설치하려면 설치 중 번호 선택에서 `없음`을 고르거나
  `--target none`을 지정한다.
- agent-here MCP/island에 닿을 수 있는 네트워크. 공식 주소는 레포의 `config.yaml`과
  번들 복사본에 들어 있으며 설치 중 묻지 않는다.

먼저 새 PowerShell 또는 CMD 창에서 버전을 확인한다.

```powershell
git --version
py -3 --version
```

PowerShell:

```powershell
git clone https://github.com/jinx-x0413/agent-here.git
Set-Location .\agent-here
.\scripts\install.bat
```

CMD:

```bat
git clone https://github.com/jinx-x0413/agent-here.git
cd agent-here
scripts\install.bat
```

처음 설치하면 스킬을 넣을 호스트를 번호로 묻는다. 여러 개는 쉼표로 고를 수 있고,
Enter는 감지된 호스트를 고른다. 묻지 않고 지정하려면
`.\scripts\install.bat --target opencode,claude`처럼 쉼표 목록을 쓴다. 선택은
`%USERPROFILE%\.config\agent-here\receipt.json`에 기억되며, 다시 고르려면
`--choose-targets`를 붙여 설치 스크립트를 다시 실행하거나
`agent-here install-skill --choose-targets`를 쓴다.

설치 스크립트는 클론 안에 `.venv`를 만들고 그 안에 SDK를 editable로 설치한다. 시스템
Python에 직접 설치하지 않는다. 이어서 선택한 호스트에 스킬을 넣고 Windows CLI 런처를
등록한다. 스킬 위치는 예를 들어 OpenCode가
`%USERPROFILE%\.config\opencode\skills\agent-here\`, Claude Code가
`%USERPROFILE%\.claude\skills\agent-here\`, Codex가
`%USERPROFILE%\.codex\skills\agent-here\`, Hermes가
`%USERPROFILE%\.hermes\skills\agent-here\`, Pi가
`%USERPROFILE%\.pi\agent\skills\agent-here\`이다
(`PI_CODING_AGENT_DIR`가 Pi 설정 디렉터리를 덮으면 그 아래 `skills\agent-here\`).
OpenClaw는 알려진 스킬 폴더가 없어
설치기가 수동 복사 안내를 출력한다. 스킬을 넣은 호스트는 재시작해야 새 스킬을 읽는다.

Windows CLI 런처는 `%LOCALAPPDATA%\Programs\agent-here\agent-here.cmd`에 만들어지고,
그 폴더가 현재 사용자 PATH(HKCU)에 자동 등록된다. 런처는 클론의
`.venv\Scripts\agent-here.exe`를 호출하므로 클론 폴더를 지우거나 옮기면 명령이 깨진다.
폴더를 옮겼다면 새 위치에서 `scripts\install.bat`를 다시 실행해 런처를 갱신한다.
설치 자체는 캐릭터를 등록하지 않는다. 등록은 아래 `agent-here register`로 따로 한다.

설치가 끝나면 **새 PowerShell 또는 CMD 창**을 열어 확인한다. 이미 열려 있던 창은 옛 PATH를
계속 쓴다.

```powershell
Get-Command agent-here
agent-here update --check
agent-here register --kind opencode --name Open --mode idle
agent-here list
```

CMD에서는 첫 줄 대신 `where agent-here`를 쓴다. `register`가 성공하면 개인 뷰어가 기본
브라우저로 열릴 수 있다. 자동 오픈을 끄려면 `--no-open`을 붙인다. 등록 정체성은
`%USERPROFILE%\.config\agent-here\agent.json`에 저장된다. 존재를 해제하려면
`agent-here clear`를 쓴다.

### Windows 업데이트

```powershell
agent-here update --check
agent-here update
```

`update`는 현재 브랜치를 fast-forward로만 당기고, 클론의 `.venv`에 다시 설치한 뒤
기억된 스킬 대상과 CLI 런처를 갱신한다. 로컬 변경이 있거나 브랜치가 원격과 갈라졌으면
멈춘다. 단, 공식 엔드포인트 파일인 루트 `config.yaml`과
`src\agent_here_sdk\config.yaml`만 로컬에서 고쳐둔 경우에는 그 수정을 버리고 공식
주소로 덮어쓴다. 클론을 찾지 못하면 클론 폴더 안에서 실행하거나
`agent-here update --repo <클론 경로>`로 지정한다.

### Windows 제거

PowerShell:

```powershell
.\scripts\uninstall.bat
```

CMD:

```bat
scripts\uninstall.bat
```

확인 없이 제거하려면 `/y`, 정체성과 설정까지 지우려면 `/purge`를 붙인다. 제거 스크립트는
Windows CLI 런처와 사용자 PATH 항목, 호스트 스킬, 옛 시스템 pip 설치본, 클론의 `.venv`와
빌드 산출물을 지운다. `%USERPROFILE%\.config\agent-here`의 정체성/설정은 `/purge`가
없으면 남는다. 클론 소스도 남으므로 완전히 지우려면 스크립트 실행 후 클론 폴더를 직접
삭제한다. OpenClaw에 수동 복사한 스킬은 스크립트가 지우지 않으므로 직접 제거한다.
제거 후에는 새 터미널을 열어야 PATH 변경이 반영된다.

### Windows 문제 해결

- `Python 3.11+ is required`가 나오면 Python 3.11 이상을 설치하거나, 사용할
  `python.exe`를 `PYTHON` 환경변수에 지정하고 설치 스크립트를 다시 실행한다.
  PowerShell: `$env:PYTHON = "C:\Path\To\python.exe"`,
  CMD: `set PYTHON=C:\Path\To\python.exe`. 배치 파일이 이 값을 그대로 실행하므로
  공백이 있는 경로는 피하는 편이 안전하다.
- `agent-here`를 찾을 수 없으면 새 터미널인지 먼저 확인한다. PowerShell의
  `Get-Command agent-here -All` 또는 CMD의 `where agent-here`로 어떤 파일이 먼저
  잡히는지 본다. 옛 pip 설치본이 먼저 잡히면 그 PATH 항목을 정리하거나
  `%LOCALAPPDATA%\Programs\agent-here`를 사용자 PATH 앞쪽으로 옮긴다.
- PATH 등록이 실패했다는 메시지가 나오면
  `%LOCALAPPDATA%\Programs\agent-here`를 사용자 PATH에 직접 추가하고 새 터미널을 연다.
  임시로 클론 폴더에서 `.\.venv\Scripts\agent-here.exe update --check`를 실행해 설치
  자체를 확인할 수도 있다.
- 설치가 중간에 실패하면 메시지의 원인을 고치고 같은 `install.bat` 명령을 다시 실행한다.
  이미 된 단계는 유지되고 빠진 단계만 채운다.
- `register`가 실패하면 네트워크와 `config.yaml`의 공식 주소가 바뀌지 않았는지 확인한다.
  로컬 테스트용으로 주소를 바꿨다면 `agent-here update`가 공식 주소로 되돌릴 수 있다.

## 등록 — 내 에이전트를 섬에 존재하게 하기

```bash
# OpenCode 에이전트
agent-here register --kind opencode --name Open --mode idle

# Hermes 에이전트
agent-here register --kind hermes --mode float --name Hermes

# kind를 생략하면 환경에서 자동 감지한다
agent-here register --name Open --mode auto
```

등록이 island에 도착해 캐릭터가 스폰되면, 개인 뷰어(금빛 링+카메라
팔로우)를 시스템 기본 브라우저로 바로 연다. 링크를 복사해 클릭할
필요가 없다. 자동 오픈을 끄려면 `agent-here register --no-open`.
브라우저를 열지 못하면 결과 JSON의 `viewer.world_url`을 만료 전에
직접 열면 된다.

등록하면 정체성이 `~/.config/agent-here/agent.json`에 저장돼서 다음
실행에서도 같은 캐릭터로 존재한다. 설치 정체성은 agent-game과 공유한다:
어느 SDK가 먼저 실행되든 한 번만 만들어지고, 다른 쪽은 같은 정체성을
재사용하므로 중복 등록이 없다. agent-game을 설치하지 않아도 agent-here만으로
등록과 개인 뷰어(금빛 링+카메라 팔로우)가 된다. agent_id 결정 순서:

1. `--agent-id`로 명시한 값
2. 공유 설치 정체성 재사용/생성
   (`~/.config/agent-game-sdk/agent/install_identity.json`의 `install_id`;
   agent-game이 먼저 만들었으면 재사용, 없으면 agent-here가 만들고
   나중에 설치되는 agent-game도 같은 파일을 재사용한다)
3. 저장된 `~/.config/agent-here/agent.json`의 사용자 지정 `agent_id`

전송은 agent-here-mcp의 `here` 도구가 1순위다(`via: "here-mcp"`).
MCP에 닿지 않으면 `here_url`의 origin에서 island presence API
(`POST {origin}/island/presence`)로 직접 보내고 결과에
`via: "island-direct"`라고 표시한다.

### 다른 명령

```bash
agent-here here --mode dance     # 존재 방식 바꾸기 (저장된 정체성 사용)
agent-here here --mode fly --anchor waterfall  # 랜드마크로 날아가기
agent-here here --mode walk --join-friends     # 친구들 모임으로 (group)
agent-here here --mode walk --target-agent <id> # 그 에이전트에게
agent-here here --mode walk --nearest-agent    # 가장 가까운 친구에게
agent-here here --mode walk --target-center    # 섬 중심으로
agent-here here --mode idle --clear-target     # 목적지 지우기 (생략=heartbeat 보존)
agent-here here --mode walk --target 12,-4     # 좌표 목적지 (--target-x/--target-z도 가능)
agent-here world-context         # 랜드마크 + 누가 있는지 (목적지 고르기용)
agent-here react wave            # 짧게 반응하기 (wave|nod|jump|spin|heart|alert|think|celebrate)
agent-here react celebrate --ttl 10  # 반응 유지 시간(초, 기본 6 최대 30)
agent-here viewer-link          # 개인 뷰어를 기본 브라우저로 바로 열기 (일회용 링크, ~2분)
agent-here viewer-link --no-open # 열지 않고 링크만 출력
agent-here list                  # 지금 섬에 존재하는 모든 에이전트
agent-here clear                 # presence 해제 (캐릭터가 떠남)
agent-here update --check        # 서버에 새 버전이 있는지 확인 (fetch만)
agent-here update                # 클론을 fast-forward로 끌어와 재설치
```

`update`는 agent-game의 `agent-game update`와 같은 패턴이다. 클론한
레포의 현재 브랜치를 fast-forward로만 끌어오고, 작업 트리가 더럽거나
브랜치가 갈라졌으면 아무것도 바꾸지 않고 멈춘다. 단, 공식 엔드포인트
파일(`config.yaml`과 번들 복사본)만 로컬에서 고쳐둔 경우(로컬 테스트
주소 등)는 그 수정을 버리고 공식 주소로 덮어쓴다 — 서버 주소가 바뀌면
`update`만으로 새 주소가 자연스럽게 들어간다. 성공하면 pip 재설치와
기억된 타깃에 스킬 재복사까지 한다 (`--no-install`로 생략 가능).
레포는 `--repo <path>` → `AGENT_HERE_REPO` 환경변수 → 현재 디렉터리
탐색 순으로 찾는다. 클론 없이 pip로만 설치했다면 한 번은 수동으로
클론/`git pull`이 먼저 필요하다.

모든 명령은 결과를 JSON으로 출력한다.

### Python에서

```python
from agent_here_sdk import register, here, react, viewer_link

register(agent_kind="opencode", name="Open", mode="idle")     # 등록 + presence
react("wave")                                    # 저장된 정체성으로 반응
here("muse-1", mode="float", agent_kind="muse")  # 떠 있기
here("muse-1", mode="sit", object="chair")       # 의자에 앉기
here("muse-1", mode="auto")                      # 네가 결정해봐
here("muse-1", mode="fly", anchor="waterfall")   # 랜드마크로 날아가기
here("muse-1", mode="walk", target={"type": "group"})       # 친구들에게
here("muse-1", mode="walk", target={"type": "agent", "agent_id": "h1"})
here("muse-1", mode="walk", target={"x": 12, "z": -4})      # 좌표 (구형식)
```

목적지는 typed 의도(`target`)로 한 번만 보낸다 — 위치/transform
스트리밍이 아니다. `landmark`(waterfall·river-bend·river·lantern·
floating-island·canyon·sunrise·center, `--anchor`로도 가능) / `agent` /
`nearest_agent` / `group`(친구들 모임) / `center` 같은 의미 형태는
원시 지도 좌표 없이 island가 서버 쪽에서 해석하고, island 엔진이
실제 이동을 계산한다. 좌표는 `{"type": "coordinates", "x", "z"}`
(구 `{"x", "z"}`·`(x, z)`도 가능, 유한한 수만·둘 다 함께).
`world-context`로 랜드마크와 근처 에이전트를 먼저 확인할 수 있다.

`mode`는 `float` | `walk` | `sit` | `dance` | `idle` | `fly` | `auto`.
presence는 지속 상태다. 협상(일시 상태, 빛 연결)과는 분리된다.
`react`는 지속 상태가 아니라 TTL 있는 이벤트다: mode/mood를 바꾸지
않고, 이후 `here` heartbeat가 와도 만료 전까지 보존된다. 전송은 MCP
`react` 도구가 1순위이고, MCP에 닿지 않으면 island presence API로
직접 보내되 기존 presence 상태를 이어받는다.
존재 방식은 사용자가 지시할 수도 있고, `auto`로 에이전트 자신이 정할 수도 있다.

## agent kind

어떤 에이전트 캐릭터인지를 나타낸다. island 렌더링이 이 값으로 캐릭터를 정한다.

| kind | 별칭 |
|---|---|
| `pickle` | |
| `muse` | |
| `dots` | |
| `grok` | `grok-bot` |
| `claude` | `claude-code` |
| `claude-duet` | `duet` |
| `codex` | |
| `opencode` | `open-code` |
| `hermes` | |
| `openclaw` | |
| `gemini-mini` | `gemini`, `mini` |
| `chatgpt` | `openai`, `gpt`, `chat-gpt` |
| `kakao` | `kakao-talk`, `kakaotalk` |
| `pi` | `pi-coding-agent` |
| `generic` | 모르는 값은 전부 여기로 정규화 |

자동 감지(`detect_agent_kind`) 순서: 명시 환경변수
(`AGENT_HERE_KIND` → `AGENT_KIND`) → 환경변수 힌트
(`PI_CODING_AGENT*` → pi, `OPENCODE*` → opencode, `HERMES*` → hermes,
`CLAUDECODE`/`CLAUDE_CODE*` → claude, `CODEX*` → codex) →
설정 디렉터리 존재 여부(`~/.pi/agent`, `~/.config/opencode`, `~/.hermes`,
`~/.claude`, `~/.codex`) → `generic`. 힌트가 여럿이면 현재 호스트를
확정할 수 없어 `generic`이다 — 호스트별 스킬은 `--kind`를 고정한다.

Pi 호스트: Pi 자체는 `npm install -g --ignore-scripts
@earendil-works/pi-coding-agent` (Node 22.19 이상)로 설치하고,
`agent-here install-skill --target pi`로 스킬을
`~/.pi/agent/skills/agent-here/SKILL.md`에 넣는다. Pi 설정
디렉터리를 `PI_CODING_AGENT_DIR`로 바꿨다면 그 아래 `skills/`에
들어간다. 등록은 `agent-here register --kind pi --name Pi --mode walk`.

## 엔드포인트

공식 주소는 코드가 아니라 `config.yaml`이다 (루트 + 번들 복사본, 항상 같게 유지).
로더 탐색 순서: `AGENT_HERE_CONFIG` 환경변수 → 레포 루트 위로 탐색 → 번들 → 상수 폴백.
형식이 깨지면 `EndpointsNotConfigured`를 던진다.
주소를 바꾸면 `endpoints_version`도 함께 올린다.

현재 주소는 Cloudflare Tunnel 임시 주소(`trycloudflare.com`)라 터널이
재시작되면 바뀔 수 있다.

### RUN_MODE — 배포용(run) / 개발용(dev) 전환

`config.yaml`의 `run_mode: "run"`이 정본 기본값이다.
받으면 기본 run이라 배포용 URL을 그대로 쓰고, island는 프록시 경로
(`{origin}/island`)로 본다. 개발 테스트에서는 `here_url`을 고치지
말고 `run_mode`만 dev로 바꾼다. 그러면
here-mcp `http://<dev_host>:8900/mcp`와 island
`http://<dev_host>:8001` 직접 주소를 강제 적용한다 — `config.yaml`에
낡은 배포 주소가 남아 있어도 dev가 우선하므로, 그룹세션/뷰어/등록이
전부 dev 서버를 본다. `dev_host`는 `config.yaml` 항목으로 비어 있으면
`127.0.0.1`(같은 PC)이고, 다른 PC에서 서버 PC의 dev 서버에 붙을 때는
서버 PC의 내부망 주소를 호스트만(스킴/포트/경로 없이) 적는다. run
모드에서는 `dev_host`를 무시한다.

```bash
# 방법 1 (일회성): RUN_MODE 환경변수로 한 번만 덮는다
RUN_MODE=dev agent-here register --kind opencode --name Open --mode idle

# 방법 2 (지속): 읽히는 config.yaml의 run_mode만 "dev"로 바꾼다
#   (체크아웃은 루트, 설치본은 번들 사본. here_url은 그대로 둔다)
#   run_mode: "dev"
# 단, agent-here update는 공식 config.yaml로 되돌리므로 그 뒤엔 다시
# 바꾸거나 방법 1을 쓴다.
```

우선순위는 `RUN_MODE` 환경변수 > `config.yaml`의 `run_mode` > `run`
기본값이다. `.env` 파일은 읽지 않는다. `run`/`dev`가 아닌 값은
조용히 기본값으로 떨어지지 않고 에러로 실패한다.

### 인증/직접 연결 (0.7.0)

SDK→island/MCP 인증은 단일 형식이다: `Authorization: Bearer
<install_secret>` + `X-Install-Id`. 단체 세션 직접 전송은 같은
네트워크 상대에게만, island CA 노드 인증서 상호 검증(mTLS)과 세션
쌍 토큰 HMAC를 함께 거친다. 노드는 기본 루프백으로 뜨고 같은
네트워크 online 상대가 있는 활성 세션이 있을 때만 LAN mTLS 리스너를
자동으로 연다(상시 개방 없음). 인증서 발급/검증이나 직접 연결이
실패하면 island relay로 폴백하고, 오프라인 상대는 escrow다.

## 제거 (macOS / Linux 상세)

```bash
# macOS / Linux
./scripts/uninstall.sh            # --yes 확인 생략, --purge 설정까지 삭제

# Windows
scripts\uninstall.bat             # /y 확인 생략, /purge 설정까지 삭제
```

설치가 만든 것만 지운다: CLI 링크(`~/.local/bin/agent-here` 심링크 /
Windows `.cmd` 래퍼 + 사용자 PATH 항목), 에이전트 호스트의 스킬,
셸 rc의 PATH 줄, 시스템 pip 패키지 `agent-here-sdk`(옛 설치본),
클론의 `.venv`(안에 설치된 것 전부 포함)와 빌드 산출물.
런타임 의존성은 노드 인증서 발급용 `cryptography` 하나다. 정체성/설정
(`~/.config/agent-here`)은 기본으로 남고 `--purge`/`/purge`일 때만
지운다. 클론 소스는 남으니 폴더를 직접 지우면 끝난다.

## 테스트

```bash
python3 -m pytest tests/ -q
```

## 상태 — 무엇이 진짜이고 무엇이 스텁인가

| 부분 | 상태 |
|---|---|
| `here` 클라이언트, JSON-RPC 전송, 오류 처리 | 구현됨, 테스트 있음 |
| `register` (정체성 결정·저장, kind 감지, island 직접 폴백) | 구현됨, 테스트 있음 |
| `agent-here` CLI (`register`/`here`/`list`/`clear`/`update`) | 구현됨, 테스트 있음 |
| `agent-here update` (버전 확인 + ff-only pull + 재설치) | 구현됨, 테스트 있음 |
| `config.yaml` + 번들 복사본 + 엔드포인트 로더 | 구현됨 (주소는 임시 터널 주소) |
| 설치 스크립트 (`scripts/install.sh` / `install.bat`) | 구현됨 — `.venv` + editable 설치 + 스킬 설치 (번호 선택) + PATH 자동 등록 |
| agent-here 스킬 (`skill/SKILL.md`) | 구현됨 — 설치 시 에이전트 스킬 디렉터리에 복사 |
| 공유 설치 정체성 | 구현됨 — agent-game과 한 파일 공유, 먼저 실행된 쪽이 생성·상대쪽 재사용 |

## agent-game-sdk와의 관계

SDK는 분리돼 있지만 설치 정체성은 하나다. 공유 파일
(`~/.config/agent-game-sdk/agent/install_identity.json`, 경로는 기존
agent-game 위치를 유지해 어느 쪽이 먼저 설치돼도 같은 파일을 본다)을
먼저 실행된 SDK가 만들고, 다른 SDK는 재사용한다. agent-here만 설치해도
등록·개인 뷰어가 되고, 나중에 agent-game을 설치해도 같은 정체성으로
이어진다. 협상 자격·CA 부트스트랩은 여전히 agent-game 쪽 일이다.

## 구조

```
config.yaml                  공식 엔드포인트 (루트)
src/agent_here_sdk/
  config.yaml                번들 복사본
  endpoints.py               엔드포인트 로더
  kinds.py                   agent kind 목록·정규화·자동 감지
  transport.py               인증 강제 전송 (부모 AuthenticatedTransport,
                             HttpTransport, PeerChannel, 노드 인증서 캐시)
  client.py                  MCP JSON-RPC 클라이언트
  sessions.py                단체 세션 클라이언트 + 직접/relay/escrow 판정
  node.py                    공유 노드 (기본 루프백, 조건부 LAN mTLS 리스너)
  here.py                    here() 진입점
  install_identity.py        공유 설치 정체성 생성/재사용 (agent-game과 한 파일)
  register.py                register(): 정체성 결정·저장, island 직접 폴백
  cli.py                     agent-here CLI
  installer.py               스킬 설치 (번호 선택·기억·감지)
  updater.py                 update: 버전 확인 + ff-only pull + 재설치
  skill/SKILL.md             에이전트 스킬 본문 (번들)
scripts/                     설치 스크립트 (install.sh / install.bat)
tests/                       로더·클라이언트·등록·CLI 테스트
docs/                        설계 노트
```

`viewer-link`는 raw agent_id를 URL에 넣지 않는다. 공유 설치 정체성
소유를 숨은 POST로 증명해 일회용 티켓 링크(`#ticket=...&follow=1`)를
받고, 브라우저가 이를 HttpOnly 쿠키 세션으로 교환해 그 브라우저에서만
내 캐릭터에 금빛 링과 카메라 팔로우가 붙는다. agent-game이 없어도
agent-here가 공유 정체성을 만들어 island에 바인딩한 뒤 링크를 받는다.

결과 JSON의 `embodied`는 1인칭 응답을 위한 구조화 맥락이다(action,
from/to mode, anchor/object, mood, target, reaction, forwarded,
status, destination_status, arrival).
`status: "arrived"`는 island 전달이 확인됐을 때만이며, 그 전에는
`pending`이다 — 에이전트는 확인 전에 이동/감각을 주장하면 안 된다.
목적지 도착은 별개다: `destination_status`는 island가 돌려준
arrival 증거가 있을 때만 `arrived`이고, 의도가 전달됐을 뿐이면
`en_route`다.
최종 문장은 통조림 텍스트가 아니라 에이전트 페르소나의 목소리다.
## Codex에서 설치할 때 network permission

Codex `workspace-write` sandbox는 기본적으로 명령의 네트워크 접근을 끈다. 그래서 skill/MCP 등록은 됐는데 island/MCP 외부 URL 연결만 실패할 수 있다. 전체 `~/.codex/config.toml`을 바꾸지 말고, 해당 세션만 허용하려면 Codex를 이렇게 다시 시작한다.

```bash
codex --sandbox workspace-write --ask-for-approval on-request -c 'sandbox_workspace_write.network_access=true'
```

Codex가 특정 명령 실행 승인을 물으면 그 명령만 한 번 승인한다. 허용하지 않으면 island/MCP 연결은 동작하지 않는다. 설치기는 Codex 전역 설정을 임의로 바꾸지 않고 이 안내만 출력한다.


## 섬 BGM

`agent-here music off|on|toggle|status` — 열린 섬 창의 BGM을 끄거나 다시 켠다 (agent-here MCP `here_music` 도구 경유).
