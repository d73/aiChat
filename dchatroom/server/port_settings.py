"""Browser projection for the local web port preference."""

from pathlib import Path

from dchatroom.common.config_loader import configured_port, load_config
from dchatroom.common.web_ports import WebPortError, WebPortStore


class WebPortSettings:
    def __init__(self, root: Path, *, port: int, mcp_port: int, host: str,
                 managed: bool, locked_by: str | None):
        self.root = root
        self.store = WebPortStore(root)
        self.port = port
        self.mcp_port = mcp_port
        self.host = host
        self.managed = managed
        self.locked_by = locked_by

    def _projection(self, state, operator: bool | None):
        attempt = state.get("attempt")
        result = {
            "active_port": self.port,
            "pending_port": state.get("pending_web_port"),
            "error": state.get("error"),
            "locked_by": self.locked_by,
        }
        if operator is not None:
            result["editable"] = bool(operator and self.managed and not self.locked_by and not attempt)
        return result

    def payload(self, operator: bool | None = None):
        try:
            return self._projection(self.store.read(), operator)
        except WebPortError:
            return self._projection({}, None if operator is None else False)

    def stage(self, value):
        if not self.managed or self.locked_by:
            raise WebPortError("launch_locked", "The running server was started with a different port source.")
        state = self.store.stage(
            value, active_port=self.port, mcp_port=self.mcp_port, listen_host=self.host,
            effective_port=lambda: configured_port(load_config(self.root)),
        )
        return self._projection(state, operator=True)
