#!/usr/bin/env sh
# agentchattr — starts server (if not running) + MiniMax API agent wrapper
# Usage: sh start_minimax.sh
# Requires MINIMAX_API_KEY environment variable.
cd "$(dirname "$0")/.."

PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
else
    echo "Python 3 is required but was not found on PATH."
    exit 1
fi

ensure_venv() {
    if [ -d ".venv" ] && [ ! -x ".venv/bin/python" ]; then
        echo "Recreating .venv for this platform..."
        rm -rf .venv
    fi

    if [ ! -x ".venv/bin/python" ]; then
        echo "Creating virtual environment..."
        "$PYTHON_BIN" -m venv .venv || {
            echo "Error: failed to create .venv with $PYTHON_BIN."
            exit 1
        }
        .venv/bin/python -m pip install -q -r requirements.txt || {
            echo "Error: failed to install Python dependencies."
            exit 1
        }
    fi
    .venv/bin/python -c 'import regex' >/dev/null 2>&1 || {
        .venv/bin/python -m pip install -q -r requirements.txt || {
            echo 'Error: failed to install Python dependencies.'
            exit 1
        }
    }
}

# Check API key
if [ -z "$MINIMAX_API_KEY" ]; then
    echo "Error: MINIMAX_API_KEY environment variable is not set."
    echo "Get an API key at https://platform.minimax.io"
    echo "Then: export MINIMAX_API_KEY=your-key-here"
    exit 1
fi

ensure_venv

sh macos-linux/start.sh --ensure-agent-server || exit 1

.venv/bin/python wrapper_api.py minimax
