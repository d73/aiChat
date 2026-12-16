from aichat.server import app as room
from aichat.server.context import AppContext


def test_application_instances_do_not_share_runtime_state():
    first, second = room.create_app(), room.create_app()
    left, right = first.state.context, second.state.context
    assert isinstance(left, AppContext)
    assert first is left.app and second is right.app
    for key in ("config", "ws_clients", "room_settings", "_routing_refresh_lock",
                "agent_hats", "_away_state", "_websockets", "job_write_handlers",
                "message_dispatcher", "_agent_last_channel"):
        assert getattr(left, key) is not getattr(right, key)
    left.room_settings["channels"].append("first-only")
    assert "first-only" not in right.room_settings["channels"]
    left.jobs = object()
    assert left.job_write_handlers.get_jobs() is left.jobs
    assert right.job_write_handlers.get_jobs() is None
    left.set_shutdown_hook(lambda: None)
    assert right._shutdown_hook is None
    assert first is not room.app
