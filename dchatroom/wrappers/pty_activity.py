"""Classify bounded PTY screen snapshots without reading a Windows console."""

from itertools import zip_longest

from dchatroom.wrappers.pattern_loader import PatternStore


_ACTIVE_CELL_THRESHOLD = 10
_QUIET_POLL_THRESHOLD = 5


def _classify_screen(rows, patterns):
    if rows is None:
        return 'unavailable'
    try:
        state, _ = patterns.classify(rows)
    except (OSError, ValueError, TypeError, RuntimeError):
        return 'unavailable'
    return state


def _changed_cells(previous, current):
    return sum(
        sum(old_cell != new_cell for old_cell, new_cell in zip(old, new)) + abs(len(old) - len(new))
        for old, new in zip_longest(previous, current, fillvalue='')
    )


def get_activity_checker(client, agent_name='unknown', trigger_flag=None, pattern_store=None):
    patterns = pattern_store or PatternStore(agent_name)
    previous = None
    activity = None
    quiet = 0
    needs = False
    ready = False

    def check():
        nonlocal previous, activity, quiet, needs, ready
        ready = False
        # Clear the queued-prompt flag before polling. Only the screen supplies activity evidence.
        if trigger_flag and trigger_flag[0]:
            trigger_flag[0] = False
        rows = client.screen()
        state = _classify_screen(rows, patterns)
        if state == 'unavailable':
            previous = None
            activity = None
            quiet = 0
            needs = False
            return None

        current = tuple(rows)
        needs = state == 'needs_input'
        ready = state == 'idle'
        if needs or ready:
            activity = False
            quiet = _QUIET_POLL_THRESHOLD if ready else 0
        elif state == 'working':
            activity, quiet = True, 0
        elif previous is not None:
            if _changed_cells(previous, current) >= _ACTIVE_CELL_THRESHOLD:
                activity, quiet = True, 0
            else:
                quiet += 1
                if quiet >= _QUIET_POLL_THRESHOLD:
                    activity = False

        previous = current
        return activity

    check.needs_input = lambda: needs
    check.input_ready = lambda: ready
    return check
