#!/usr/bin/env bash
# Instalator Faustyny. Wszystko trafia do katalogu domowego; nie potrzebuje uprawnień administratora.
set -euo pipefail

SITE="${FAUSTYNA_SITE:-__SITE__}"
PACKAGE="__PACKAGE__"
ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/faustyna"
BIN="$HOME/.local/bin"

say() { printf '  %s\n' "$*"; }
stop() { printf '\n  %s\n' "$*" >&2; exit 1; }

# Run a noisy step quietly, but show its output when it fails.
quiet() {
  local log
  log="$(mktemp)"
  if ! "$@" >"$log" 2>&1 </dev/null; then
    cat "$log" >&2
    rm -f "$log"
    stop "Instalacja się nie udała. Powyżej jest przyczyna. Możesz bezpiecznie uruchomić tę samą komendę jeszcze raz."
  fi
  rm -f "$log"
}

install_uv() {
  curl -fsSL https://astral.sh/uv/0.14.0/install.sh | UV_UNMANAGED_INSTALL="$ROOT/bin" sh
}

install_claude() {
  curl -fsSL https://claude.ai/install.sh | bash
}

# The whole script is a function, so a download cut in half runs nothing.
main() {
  printf '\n  Faustyna\n\n'

  case "$(uname -s)" in
    Darwin | Linux) ;;
    *) stop "Faustyna działa na macOS i Linuksie. Na Windowsie uruchom tę komendę w WSL." ;;
  esac
  if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
    stop "Uruchom tę komendę bez sudo."
  fi
  if ! git --version >/dev/null 2>&1; then
    if [ "$(uname -s)" = Darwin ]; then
      stop "Brakuje narzędzi Apple. Uruchom: xcode-select --install, a potem tę komendę jeszcze raz."
    fi
    stop "Brakuje programu git. Zainstaluj go (np. sudo apt install git) i uruchom tę komendę jeszcze raz."
  fi

  local user_path="$PATH"
  export PATH="$BIN:$PATH"
  export UV_TOOL_DIR="$ROOT/tools" UV_TOOL_BIN_DIR="$BIN" UV_PYTHON_INSTALL_DIR="$ROOT/python"
  mkdir -p "$ROOT" "$BIN"

  say "Przygotowuję instalację..."
  [ -x "$ROOT/bin/uv" ] || quiet install_uv

  say "Pobieram Faustynę..."
  quiet "$ROOT/bin/uv" tool install --no-cache --force --reinstall --managed-python --python 3.13 \
    "faustyna[node] @ $SITE/$PACKAGE"

  if ! command -v claude >/dev/null 2>&1; then
    say "Pobieram Claude Code..."
    quiet install_claude
  fi

  # Adds ~/.local/bin to the shell profile when the user's own PATH lacks it.
  PATH="$user_path" "$ROOT/bin/uv" tool update-shell >/dev/null 2>&1 || true

  printf '\n  Gotowe. Następnym razem otwórz nowy terminal i wpisz: faustyna\n\n'
  # stdin is this script, so the program gets the terminal itself.
  if [ -z "${FAUSTYNA_NO_START:-}" ] && [ -t 1 ] && (: </dev/tty) 2>/dev/null; then
    exec "$BIN/faustyna" </dev/tty
  fi
}

main "$@"
