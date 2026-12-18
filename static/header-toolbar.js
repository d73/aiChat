(function () {
    'use strict';

    const toolbar = document.getElementById('header-toolbar');
    const awayButton = document.getElementById('away-toggle');
    const awayBanner = document.getElementById('away-banner');
    const idleInput = document.getElementById('idle-away-minutes');
    const idleStatus = document.getElementById('idle-away-status');
    const idleError = document.getElementById('idle-away-error');
    const awayOffLabel = awayButton.dataset.hint;
    const modifierKeys = new Set(['Alt', 'AltGraph', 'CapsLock', 'Control', 'Meta', 'NumLock', 'ScrollLock', 'Shift']);
    let awayOn = null;
    let awaySettingsReceived = false;
    let awayRevision = null;
    let reportedAwayRevision = null;
    let lastActivityAt = -Infinity;
    let pendingAway = null;
    let savedIdleMinutes = null;
    let idleDraft = false;
    let idleErrorMessage = '';
    let pendingIdle = null;

    function reorderableButtons() {
        return Array.from(toolbar.querySelectorAll(':scope > [data-reorderable]'));
    }

    function apply(order) {
        const buttons = new Map(reorderableButtons().map(button => [button.id, button]));
        if (Array.isArray(order) && order.includes('jobs-toggle') && !order.includes('inbox-toggle')) {
            order = [...order];
            order.splice(order.indexOf('jobs-toggle') + 1, 0, 'inbox-toggle');
        }
        if (Array.isArray(order) && order.length === buttons.size - 1 && !order.includes(awayButton.id)) {
            order = [...order, awayButton.id];
        }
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
            const revision = typeof away.revision === 'string' && away.revision ? away.revision : null;
            if (awayRevision !== revision) {
                resetActivityRevision();
                awayRevision = revision;
            }
            awayOn = away.on;
            awayButton.setAttribute('aria-pressed', String(awayOn));
            awayButton.dataset.hint = awayOn ? 'Turn off Away' : awayOffLabel;
            awayBanner.hidden = !awayOn;
        }
        if (pendingAway && pendingAway.id === requestId) {
            finishAwayRequest(away?.on === pendingAway.on ? null : 'The server did not apply the requested setting.');
        }
    }

    function renderIdleMinutes() {
        idleInput.disabled = savedIdleMinutes === null;
        idleInput.readOnly = pendingIdle !== null;
        if (!idleDraft) idleInput.value = String(pendingIdle?.minutes ?? savedIdleMinutes ?? 0);
        idleInput.setAttribute('aria-invalid', String(idleDraft && Boolean(idleErrorMessage)));
        idleStatus.textContent = pendingIdle ? 'Saving…' : idleErrorMessage ? 'Not saved'
            : savedIdleMinutes > 0 ? 'Active' : 'Disabled';
        idleStatus.dataset.active = String(idleStatus.textContent === 'Active');
        idleError.hidden = !idleErrorMessage;
        idleError.textContent = idleErrorMessage
            ? `${idleErrorMessage}\nKeeping saved value: ${savedIdleMinutes} min.` : '';
    }

    function finishIdleRequest(message = '') {
        clearTimeout(pendingIdle?.timeout);
        pendingIdle = null;
        idleErrorMessage = message;
        renderIdleMinutes();
    }

    function updateIdleMinutes(minutes, requestId) {
        const acknowledged = pendingIdle && pendingIdle.id === requestId;
        if (Number.isSafeInteger(minutes) && minutes >= 0 && minutes !== savedIdleMinutes) {
            savedIdleMinutes = minutes;
            if (!acknowledged) renderIdleMinutes();
        }
        if (acknowledged) {
            finishIdleRequest(minutes === pendingIdle.minutes ? '' : 'The room did not save the change.');
        }
    }

    function setupIdleMinutes(sendSettings) {
        function commit() {
            if (!idleDraft || pendingIdle || savedIdleMinutes === null) return;
            const minutes = idleInput.valueAsNumber;
            const wholeMinutes = /^\d+$/.test(idleInput.value);
            if (!wholeMinutes || !Number.isSafeInteger(minutes)) {
                idleErrorMessage = wholeMinutes ? 'Enter no more than 9,007,199,254,740,991 minutes.'
                    : 'Enter a whole number of minutes (0 or higher).';
                renderIdleMinutes();
                return;
            }
            idleDraft = false;
            if (minutes === savedIdleMinutes) {
                renderIdleMinutes();
                return;
            }

            const id = crypto.getRandomValues(new Uint32Array(2)).join('-');
            try {
                sendSettings({ idle_away_minutes: minutes }, id);
                const timeout = setTimeout(() => finishIdleRequest('The room did not confirm the change.'), 5000);
                pendingIdle = { id, minutes, timeout };
                renderIdleMinutes();
            } catch (error) {
                finishIdleRequest(error.message);
            }
        }
        idleInput.addEventListener('input', () => {
            idleDraft = true;
            idleErrorMessage = '';
            renderIdleMinutes();
        });
        idleInput.addEventListener('blur', commit);
        idleInput.addEventListener('keydown', event => {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            commit();
        });
    }

    function resetActivityRevision() {
        awayRevision = null;
        reportedAwayRevision = null;
        lastActivityAt = -Infinity;
    }

    function setupActivity(sendActivity) {
        function report(event) {
            if (!event.isTrusted || document.visibilityState !== 'visible' || !awayRevision) return;
            const onMoon = event.composedPath().includes(awayButton);
            if (event.type === 'keydown') {
                if (event.repeat || modifierKeys.has(event.key) || !event.key || event.key === 'Unidentified') return;
                if (onMoon && (event.key === 'Enter' || event.key === ' ')) return;
            } else if (onMoon || event.button !== 0) {
                return;
            }
            if (awayOn ? reportedAwayRevision === awayRevision : performance.now() - lastActivityAt < 1000) return;
            if (!sendActivity(awayRevision)) return;
            if (awayOn) reportedAwayRevision = awayRevision;
            lastActivityAt = performance.now();
        }
        document.addEventListener('click', event => {
            if (!toolbar.contains(event.target)) report(event);
        }, true);
        // Reorder's earlier capture listener suppresses pointer-drop clicks here.
        toolbar.addEventListener('click', report, true);
        document.addEventListener('keydown', report, true);
    }

    function setupAway(sendSettings) {
        setupIdleMinutes(sendSettings);
        fetch('/api/settings', { headers: { 'X-Session-Token': window.SESSION_TOKEN } })
            .then(response => response.ok ? response.json() : null)
            .then(settings => {
                if (awaySettingsReceived) return;
                updateAway(settings?.away);
                updateIdleMinutes(settings?.idle_away_minutes);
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

    function setup(save, sendSettings, sendActivity) {
        const status = document.getElementById('header-toolbar-order-status');
        for (const button of reorderableButtons()) {
            button.setAttribute('aria-keyshortcuts', 'Alt+Shift+ArrowLeft Alt+Shift+ArrowRight');
        }
        window.setupHorizontalReorder(toolbar, {
            label: button => button === awayButton ? 'Away' : button.dataset.hint,
            previewLabel: false,
            wrap: true,
            status,
            move(button, anchor, after) {
                const all = reorderableButtons();
                const buttons = all.filter(item => !item.hasAttribute('data-hidden-control'));
                const from = buttons.indexOf(button);
                if (from < 0 || button === anchor || !buttons.includes(anchor)) return false;
                buttons.splice(from, 1);
                const to = buttons.indexOf(anchor) + Number(after);
                if (from === to) return false;
                buttons.splice(to, 0, button);
                let visibleIndex = 0;
                const order = all.map(item => item.hasAttribute('data-hidden-control')
                    ? item.id : buttons[visibleIndex++].id);
                apply(order);
                save({ toolbar_order: order });
                return true;
            },
        });
        setupAway(sendSettings);
        setupActivity(sendActivity);
    }

    window.HeaderToolbar = { apply, setup, updateAway, updateIdleMinutes, resetActivityRevision };
})();
