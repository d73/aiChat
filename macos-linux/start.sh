#!/usr/bin/env sh
# aiChat - starts the server only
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

server_probe() {
    .venv/bin/python - "$@" <<'PYTHON'
import http.client
import json
import sys
import time
from contextlib import closing

port = int(sys.argv[1])

def probe(timeout):
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as connection:
            connection.request("GET", "/api/ready")
            response = connection.getresponse()
            payload = json.loads(response.read(4096)) if response.status == 200 else None
    except ConnectionRefusedError:
        return 2
    except (ValueError, OSError, http.client.HTTPException):
        return 1
    ready = (isinstance(payload, dict) and payload.get("service") == "dchatroom"
             and payload.get("ready") is True)
    if ready:
        degraded = payload.get("degraded")
        if isinstance(degraded, list) and "data_maintenance" in degraded:
            print("aiChat maintenance error: Log and history cleanup is failing. "
                  "Check the server log for details.", file=sys.stderr)
    return 0 if ready else 1

if len(sys.argv) > 2:
    deadline = time.monotonic() + 15
    status = probe(1)
    while status and time.monotonic() < deadline:
        time.sleep(0.5)
        status = probe(1)
else:
    status = probe(3)
sys.exit(status)
PYTHON
}

ensure_agent_server() {
    launch_config=$(.venv/bin/python -c '
from contextlib import redirect_stdout
from pathlib import Path
import sys
from aichat.common.config_loader import configured_port, load_config
with redirect_stdout(sys.stderr):
    config = load_config()
port = configured_port(config)
if type(port) is not int or not 1 <= port <= 65535:
    sys.exit("server.port must be an integer between 1 and 65535")
print(port)
from aichat.paths import logs_dir
print(logs_dir(Path(config.get("server", {}).get("data_dir", "./data"))))
    ') || return 1
    {
        IFS= read -r port
        IFS= read -r log_dir
    } <<EOF
$launch_config
EOF

    server_probe "$port"
    probe=$?
    if [ "$probe" -eq 0 ]; then
        return 0
    fi
    if [ "$probe" -eq 2 ]; then
        if [ "$(uname -s)" = "Darwin" ]; then
            osascript -e "tell app \"Terminal\" to do script \"cd '$(pwd)' && .venv/bin/python scripts/run.py\"" >/dev/null 2>&1 || return 1
        elif command -v gnome-terminal >/dev/null 2>&1; then
            gnome-terminal -- sh -c "cd '$(pwd)' && .venv/bin/python scripts/run.py; printf 'Press Enter to close... '; read _" || return 1
        elif command -v xterm >/dev/null 2>&1; then
            xterm -e sh -c "cd '$(pwd)' && .venv/bin/python scripts/run.py" &
        else
            mkdir -p "$log_dir" || return 1
            .venv/bin/python scripts/run.py > "$log_dir/server.log" 2>&1 &
        fi
    fi

    if server_probe "$port" --wait; then
        return 0
    fi
    echo "aiChat did not become ready on port $port. Check the server output." >&2
    return 1
}

if [ "${1:-}" = "--ensure-agent-server" ]; then
    ensure_agent_server
    exit "$?"
fi

ensure_venv

.venv/bin/python scripts/run.py
code=$?
echo ""
echo "=== Server exited with code $code ==="
exit "$code"
