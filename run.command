#!/bin/zsh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
PYTHON_BIN="$VENV_DIR/bin/python3"

cd "$SCRIPT_DIR"

if [ ! -x "$PYTHON_BIN" ]; then
  /usr/bin/env python3 -m venv "$VENV_DIR"
fi

if ! "$PYTHON_BIN" -c "import paramiko, tkinterdnd2" >/dev/null 2>&1; then
  "$PYTHON_BIN" -m pip install -r "$SCRIPT_DIR/requirements.txt"
fi

# Run the app in the background
"$PYTHON_BIN" "$SCRIPT_DIR/app.py" > /dev/null 2>&1 &

# Close the terminal window automatically
(sleep 0.5; osascript -e 'tell application "Terminal" to close (every window whose name contains "run.command")') > /dev/null 2>&1 &
exit
