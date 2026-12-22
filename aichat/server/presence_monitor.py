"""Per-runner disconnect debounce and status change detection."""


class PresenceMonitor:
    def __init__(self, presence):
        self._presence = presence
        self._offline = set()
        self._online = set()
        self._active = set()
        self._needs_input = set()

    @property
    def confirmed_offline(self):
        return frozenset(self._offline)

    def poll(self, now, registry, expired, post_leave):
        # Recheck after crash expiry, which may race with a renewed lease.
        self._offline.update(expired)
        online, active = self._presence.poll_presence(now)
        registered = set(registry.get_all_names())
        self._offline.difference_update(online)
        for name in (registered | self._online) - online:
            if name in registered and not registry.get_instance(name):
                continue
            if self._presence.consume_rename(name) or name in self._offline:
                continue
            if name not in registered and registry.is_registered(name):
                continue
            self._offline.add(name)
            post_leave(name)

        needs = {name for name in online if self._presence.is_needs_input(name)}
        self._presence.expire_status_activity()
        changed = (online, active, needs) != (self._online, self._active, self._needs_input)
        self._online, self._active, self._needs_input = online, active, needs
        return frozenset(online), changed
