/* Visual indicator for direct mentions, with a browser cache of the room preference. */
(function () {
    'use strict';
    const key = 'dchatroom-mention-alerts';
    const candidates = new WeakMap();
    const candidateSelector = '.chat-bubble, .job-msg';
    let cachedMode;
    let onChange;
    try {
        const saved = localStorage.getItem(key);
        if (saved === 'off') cachedMode = 'off';
        else if (['browser', 'sound', 'highlight'].includes(saved)) cachedMode = 'highlight';
    } catch (_) { /* private storage */ }

    function render(mode) {
        document.documentElement.dataset.mentionAlerts = mode;
        const select = document.getElementById('setting-mention-alerts');
        if (select) select.value = mode;
    }

    function apply(mode) {
        cachedMode = mode;
        render(mode ?? 'off');
        try {
            if (mode === undefined) localStorage.removeItem(key);
            else localStorage.setItem(key, mode);
        } catch (_) { /* private storage */ }
    }

    function classify(bubble, message) {
        const name = String(window.username || '').toLowerCase();
        const direct = name !== 'all' && message.sender.toLowerCase() !== name
            && window.mentionsUser(message.text);
        bubble.classList.toggle('direct-mention', direct);
    }

    function decorate(bubble, message) {
        if (!bubble || typeof message.sender !== 'string' || !message.sender
            || message.sender.toLowerCase() === 'system' || message.sender_kind === 'system'
            || !['chat', 'decision', 'suggestion'].includes(message.type || 'chat')) return;
        candidates.set(bubble, message);
        classify(bubble, message);
    }

    function usernameChanged() {
        document.querySelectorAll(candidateSelector).forEach(bubble => {
            const message = candidates.get(bubble);
            if (message) classify(bubble, message);
        });
    }

    window.MentionAlerts = {
        decorate, usernameChanged, apply,
        get cachedMode() { return cachedMode; },
        onChange(callback) { onChange = callback; },
    };
    document.addEventListener('DOMContentLoaded', () => {
        render(cachedMode ?? 'off');
        const select = document.getElementById('setting-mention-alerts');
        if (!select) return;
        select.addEventListener('change', () => {
            apply(select.value);
            onChange?.(select.value);
        });
    });
})();
