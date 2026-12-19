#!/usr/bin/env bash
# agent-here-sdk one-shot installer — macOS / Linux (Windows: scripts\install.bat).
# agent-game-sdk install.sh와 같은 구조: python 선택 -> .venv 생성 ->
# pip install -e . (editable이라 클론 코드가 곧 실행 코드) ->
# python -m agent_here_sdk install (스킬 설치 + PATH 자동 등록).
# Usage: ./scripts/install.sh [--target opencode,claude] [--choose-targets]
# --target 없이 처음 설치하면 스킬을 넣을 에이전트를 번호 선택지로 묻는다
# (선택은 기억됨). PATH 등록은 자동이며, 새 터미널 창에서 agent-here를 쓴다.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1; then PY="$cand"; break; fi
  done
fi
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Python 3.11 이상이 필요합니다. PYTHON=/path/to/python3.12 ./scripts/install.sh" >&2
  exit 1
fi
echo "--- python: $("$PY" -c 'import sys; print(sys.version.split()[0], sys.executable)') ---"
"$PY" -m venv "$ROOT/.venv"
if [ -x "$ROOT/.venv/bin/python" ]; then
  VPY="$ROOT/.venv/bin/python"
else
  VPY="$ROOT/.venv/Scripts/python.exe"
fi
"$VPY" -m pip install -U pip -q
"$VPY" -m pip install -e "$ROOT" -q
echo "--- SDK ready, running one-shot install ---"
"$VPY" -m agent_here_sdk install "$@"
echo
echo "완료. PATH는 설치 중 자동으로 등록됐다. 새 터미널 창에서 agent-here update 를 실행해라."
