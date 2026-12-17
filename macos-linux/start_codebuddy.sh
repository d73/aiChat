#!/usr/bin/env sh
# aiChat - starts server (if not running) + CodeBuddy wrapper
# Usage: sh start_codebuddy.sh
# Requires the codebuddy CLI on PATH. First launch prompts interactive login.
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
        .venv/bin/python -m pip install -q -r tools/requirements.txt || {
            echo "Error: failed to install Python dependencies."
            exit 1
        }
    fi
    .venv/bin/python -c 'import regex' >/dev/null 2>&1 || {
        .venv/bin/python -m pip install -q -r tools/requirements.txt || {
            echo 'Error: failed to install Python dependencies.'
            exit 1
        }
    }
}

# Pre-flight: check that codebuddy CLI is installed
if ! command -v codebuddy >/dev/null 2>&1; then
    echo ""
    echo "  Error: \"codebuddy\" was not found on PATH."
    echo "  Install it from https://www.codebuddy.ai/cli then try again."
    echo ""
    exit 1
fi

ensure_venv

sh macos-linux/start.sh --ensure-agent-server || exit 1

.venv/bin/python scripts/wrapper.py codebuddy
