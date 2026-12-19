#!/usr/bin/env bash
# agent-here-sdk uninstaller - macOS / Linux (Windows: scripts\uninstall.bat).
# Mirrors scripts/install.sh: removes what install created, nothing else.
#   - ~/.local/bin/agent-here symlink (only if it points into this clone)
#   - agent-here skill dirs in agent hosts
#   - the "# agent-here-sdk" PATH line install added to shell rc files
#   - system/user pip package agent-here-sdk (old `pip install .` copies)
#   - this clone's .venv (incl. everything pip installed into it),
#     build/ and egg-info
# Project dependencies: pyproject declares dependencies = [] - there are
# none to remove. Shared tools (e.g. pytest from the dev extra) are left.
# Identity/config in ~/.config/agent-here is KEPT unless --purge.
# The clone source itself is kept; delete the folder manually if wanted.
# Usage: ./scripts/uninstall.sh [--yes] [--purge]
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
YES=0; PURGE=0
for arg in "$@"; do
  case "$arg" in
    --yes|-y) YES=1 ;;
    --purge) PURGE=1 ;;
    *) echo "unknown option: $arg (use --yes and/or --purge)" >&2; exit 2 ;;
  esac
done
if ! grep -q 'name = "agent-here-sdk"' "$ROOT/pyproject.toml" 2>/dev/null; then
  echo "error: $ROOT does not look like an agent-here-sdk clone; refusing." >&2
  exit 1
fi
echo "agent-here-sdk uninstall (clone: $ROOT)"
echo "removes: CLI link, host skills, rc PATH line, system pip package, .venv"
[ "$PURGE" = 1 ] && echo "purge: also removes ~/.config/agent-here (identity/config)"
if [ "$YES" != 1 ] && [ -t 0 ]; then
  printf 'continue? [y/N] '; read -r ans
  case "$ans" in y|Y|yes|YES) ;; *) echo "cancelled"; exit 0 ;; esac
fi

# 1) CLI link - only if it is ours (symlink into this clone's .venv)
LINK="$HOME/.local/bin/agent-here"
if [ -L "$LINK" ]; then
  target="$(readlink "$LINK")"
  case "$target" in
    "$ROOT"/.venv/*) rm -f "$LINK"; echo "removed CLI link $LINK" ;;
    *) echo "kept $LINK (points elsewhere: $target)" ;;
  esac
elif [ -e "$LINK" ]; then
  echo "kept $LINK (not our symlink; system pip uninstall below may remove it)"
fi
ls "$HOME"/.local/bin/agent-here.bak-* >/dev/null 2>&1 && \
  echo "note: old backups kept: $HOME/.local/bin/agent-here.bak-*"

# 2) skill dirs install copied into agent hosts
for d in "$HOME/.config/opencode/skills/agent-here" \
         "$HOME/.claude/skills/agent-here" \
         "$HOME/.codex/skills/agent-here" \
         "$HOME/.hermes/skills/agent-here"; do
  if [ -d "$d" ]; then rm -rf "$d"; echo "removed skill $d"; fi
done

# 3) PATH line install appended to shell rc files (marked # agent-here-sdk)
for rc in "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.profile"; do
  if [ -f "$rc" ] && grep -q '# agent-here-sdk' "$rc"; then
    tmp="$(mktemp)"
    grep -v '# agent-here-sdk' "$rc" > "$tmp" && cat "$tmp" > "$rc"
    rm -f "$tmp"; echo "removed PATH line from $rc"
  fi
done

# 4) system/user pip copies (pre-venv installs). Only the project package;
#    it has no runtime dependencies to remove.
seen=""
for cand in "${PYTHON:-}" python3.13 python3.12 python3.11 python3; do
  [ -n "$cand" ] || continue
  exe="$(command -v "$cand" 2>/dev/null || true)"
  [ -n "$exe" ] || continue
  case "$exe" in "$ROOT"/.venv/*) continue ;; esac
  case " $seen " in *" $exe "*) continue ;; esac
  seen="$seen $exe"
  if "$exe" -m pip show agent-here-sdk >/dev/null 2>&1; then
    echo "uninstalling system package agent-here-sdk via $exe"
    "$exe" -m pip uninstall -y agent-here-sdk || \
      echo "warning: pip uninstall failed for $exe (externally managed?); remove manually" >&2
  fi
done

# 5) config/identity: keep unless --purge
if [ "$PURGE" = 1 ]; then
  rm -rf "$HOME/.config/agent-here"; echo "purged ~/.config/agent-here"
elif [ -d "$HOME/.config/agent-here" ]; then
  echo "kept ~/.config/agent-here (identity/config; --purge removes it)"
fi

# 6) venv + build artifacts in this clone (deps inside .venv go with it)
rm -rf "$ROOT/.venv" "$ROOT/build" "$ROOT"/src/*.egg-info
find "$ROOT/src" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "removed $ROOT/.venv and build artifacts"
echo "done. Clone source kept at $ROOT - delete the folder to finish."
echo "Open a NEW terminal so PATH/hash caches refresh."
