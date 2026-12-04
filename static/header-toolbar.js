(function () {
    'use strict';

    const toolbar = document.getElementById('header-toolbar');
    const awayButton = document.getElementById('away-toggle');
    const awayOffLabel = awayButton.title;
    const awayOnLabel = 'Away mode: On · Clears on next message or after 8h';
    let awayOn = null;
    let awaySettingsReceived = false;
    let pendingAway = null;

    function reorderableButtons() {
        return Array.from(toolbar.querySelectorAll(':scope > [data-reorderable]'));
    }

    function apply(order) {
        const buttons = new Map(reorderableButtons().map(button => [button.id, button]));
        if (!Array.isArray(order) || order.length !== buttons.size
            || new Set(order).size !== buttons.size || !order.every(id => buttons.has(id))) return;

        const focused = document.activeElement;
        for (const [index, id] of order.entries()) {
            const button = buttons.get(id);
            const current = toolbar.children[index];
            if (button !== current) toolbar.insertBefore(button, current);
        }
        if (toolbar.contains(focused) && document.activeElement !== focused) {
            focused.focus({ preventScroll: true });
        }
    }

    function finishAwayRequest(error) {
        if (pendingAway) clearTimeout(pendingAway.timeout);
        pendingAway = null;
        awayButton.removeAttribute('aria-busy');
        if (error) window.showActionError('Could not change Away mode.', error);
    }

    function updateAway(away, requestId) {
        if (typeof away?.on === 'boolean') {
            awaySettingsReceived = true;
            awayOn = away.on;
            awayButton.setAttribute('aria-pressed', String(awayOn));
            awayButton.title = awayOn ? awayOnLabel : awayOffLabel;
            awayButton.setAttribute('aria-label', awayButton.title);
        }
        if (pendingAway && pendingAway.id === requestId) {
            finishAwayRequest(away?.on === pendingAway.on ? null : 'The server did not apply the requested setting.');
        }
    }

    function setupAway(sendSettings) {
        fetch('/api/settings')
            .then(response => response.ok ? response.json() : null)
            .then(settings => {
                if (!awaySettingsReceived) updateAway(settings?.away);
            })
            .catch(() => {}); // The WebSocket also sends a settings snapshot.

        awayButton.addEventListener('click', () => {
            if (pendingAway) return;
            if (awayOn === null) {
                finishAwayRequest('Away mode is unavailable on this server.');
                return;
            }
            const on = !awayOn;
            const id = crypto.getRandomValues(new Uint32Array(2)).join('-');
            try {
                sendSettings({ away: { on } }, id);
                const timeout = setTimeout(() => finishAwayRequest('The server did not confirm the change.'), 5000);
                pendingAway = { id, on, timeout };
                awayButton.setAttribute('aria-busy', 'true');
            } catch (error) {
                finishAwayRequest(error);
            }
        });
    }

    function setup(save, sendSettings) {
        const status = document.getElementById('header-toolbar-order-status');
        for (const button of reorderableButtons()) {
            button.setAttribute('aria-keyshortcuts', 'Alt+Shift+ArrowLeft Alt+Shift+ArrowRight');
        }
        window.setupHorizontalReorder(toolbar, {
            label: button => button.title,
            previewLabel: false,
            status,
            move(button, anchor, after) {
                const buttons = reorderableButtons();
                const from = buttons.indexOf(button);
                if (from < 0 || button === anchor || !buttons.includes(anchor)) return false;
                buttons.splice(from, 1);
                const to = buttons.indexOf(anchor) + Number(after);
                if (from === to) return false;
                buttons.splice(to, 0, button);
                const order = buttons.map(item => item.id);
                apply(order);
                save({ toolbar_order: order });
                return true;
            },
        });
        setupAway(sendSettings);
    }

    window.HeaderToolbar = { apply, setup, updateAway };
})();
