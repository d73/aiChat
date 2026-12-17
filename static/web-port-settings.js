(() => {
    'use strict';

    const input = document.getElementById('setting-web-port');
    const help = document.getElementById('web-port-help');
    const access = document.getElementById('web-port-access');
    const error = document.getElementById('web-port-error');
    const status = document.getElementById('web-port-status');
    const pending = document.getElementById('web-port-pending');
    const badge = document.getElementById('web-port-pending-badge');
    const pendingTitle = document.getElementById('web-port-pending-title');
    const active = document.getElementById('web-port-active');
    const newUrl = document.getElementById('web-port-new-url');
    const copy = document.getElementById('web-port-copy');
    const undo = document.getElementById('web-port-undo');
    const undoLabel = document.getElementById('web-port-undo-label');

    const controls = document.getElementById('server-controls');
    const buttons = controls.querySelectorAll('button[data-server-action]');
    const actionStatus = document.getElementById('server-action-status');
    let controlling = false;
    let confirmed = null;
    let draft = false;
    let saving = false;
    let inlineError = '';
    let invalid = false;
    let broadcastVersion = 0;

    function setText(element, value) {
        if (element.textContent !== value) element.textContent = value;
    }

    function setStatus(message, visible = false) {
        status.classList.toggle('visually-hidden', !visible);
        setText(status, message);
    }

    function pendingUrl(port) {
        const url = new URL('/', location.origin);
        url.port = String(port);
        return url.href;
    }

    function render() {
        const shown = confirmed?.pendingPort ?? confirmed?.activePort;
        const hasPending = confirmed?.pendingPort != null;
        const mayEdit = confirmed?.canEdit === true && !confirmed.launchLocked;
        input.readOnly = !mayEdit || saving || controlling;
        for (const button of buttons) button.disabled = saving || controlling || invalid;
        if ((!draft || !mayEdit) && shown !== undefined) input.value = String(shown);
        input.setAttribute('aria-invalid', String(invalid));
        setText(help, confirmed ? `Running on ${confirmed.activePort}. Whole number, 1024–65535.` : 'Whole number, 1024–65535.');
        setText(access, mayEdit ? 'Saves on Enter or when you leave the field. The port changes at the next supported restart.'
            : confirmed?.launchLocked ? 'The current launch controls the port. It can’t be edited here.'
                : 'Only the operator can edit the port.');
        const validationError = invalid
            ? `Enter a whole number from 1024 to 65535. Keeping ${shown}.` : '';
        setText(error, validationError || inlineError || confirmed?.restartError || '');
        pending.hidden = !hasPending;
        badge.hidden = !hasPending;
        undo.hidden = !mayEdit;
        undo.disabled = saving || controlling;
        if (!hasPending) return;
        setText(pendingTitle, `Port ${confirmed.pendingPort} takes effect at the next restart.`);
        setText(active, `aiChat keeps running on ${confirmed.activePort} until then.`);
        setText(newUrl, pendingUrl(confirmed.pendingPort));
        setText(undoLabel, `Undo (keep ${confirmed.activePort})`);
    }

    function apply(state) {
        const previous = confirmed;
        confirmed = state;
        if (!state.canEdit || state.launchLocked) {
            draft = false;
            invalid = false;
        }
        if (previous?.pendingPort !== state.pendingPort && !saving) {
            if (state.pendingPort != null) setStatus(`Port ${state.pendingPort} is pending until the next restart.`);
            else if (previous?.pendingPort != null) setStatus('The pending port change was cleared.');
        }
        render();
    }

    function normalize(raw, canEdit) {
        if (!Number.isInteger(raw?.active_port) || raw.active_port < 1 || raw.active_port > 65535) return null;
        const pendingPort = Number.isInteger(raw.pending_port) && raw.pending_port >= 1024 && raw.pending_port <= 65535
            ? raw.pending_port : null;
        let restartError = '';
        if (raw.error && Number.isInteger(raw.error.attempted_port)) {
            const reason = raw.error.code === 'port_in_use' ? ' (in use)' : '';
            restartError = `Port ${raw.error.attempted_port} couldn’t start${reason}. Still running on ${raw.active_port}. The pending change was cleared.`;
        }
        return {
            activePort: raw.active_port,
            pendingPort,
            canEdit,
            restartError,
            launchLocked: typeof raw.locked_by === 'string' && Boolean(raw.locked_by),
        };
    }

    function applyBroadcast(raw) {
        const state = normalize(raw, confirmed?.canEdit ?? false);
        if (!state) return;
        if (state.activePort !== confirmed?.activePort || state.pendingPort !== confirmed?.pendingPort
            || state.restartError !== confirmed?.restartError || state.launchLocked !== confirmed?.launchLocked) {
            broadcastVersion++;
        }
        apply(state);
    }

    function applyResponse(raw, previousVersion) {
        const state = normalize(raw, raw?.editable === true);
        if (!state) return false;
        // A newer socket snapshot wins over an HTTP response that was already in flight.
        apply(previousVersion === broadcastVersion ? state : { ...confirmed, canEdit: state.canEdit });
        return true;
    }

    function setup() {
        const headers = { 'X-Session-Token': window.SESSION_TOKEN };
        const initialVersion = broadcastVersion;
        fetch('/api/settings', { headers })
            .then(response => response.ok ? response.json() : null)
            .then(data => {
                const actions = Array.isArray(data?.server_controls) ? data.server_controls : [];
                for (const button of buttons) button.hidden = !actions.includes(button.dataset.serverAction);
                controls.hidden = !controls.querySelector('button:not([hidden])');
                applyResponse(data?.web_port, initialVersion);
            })
            .catch(() => {}); // The WebSocket can still provide the effective port for display.

        async function control(button) {
            const action = button.dataset.serverAction;
            if (controlling || saving || invalid) return;
            const restart = action === 'restart';
            const next = restart && confirmed?.pendingPort ? pendingUrl(confirmed.pendingPort) : '';
            const prompt = restart
                ? 'Restart the aiChat server? Everyone will disconnect briefly.'
                    + (next ? ' Open ' + next + ' after restart.' : '')
                : 'Shut down the aiChat server? Everyone will disconnect until you start aiChat again.';
            if (!window.confirm(prompt)) return;
            controlling = true;
            render();
            let accepted = false;
            setText(actionStatus, restart ? 'Preparing restart…' : 'Requesting shutdown…');
            try {
                const response = await fetch('/api/settings/server', {
                    method: 'POST',
                    headers: { ...headers, 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action }),
                });
                const data = await response.json();
                if (!response.ok || !data.accepted) {
                    setText(actionStatus, data.error || 'Server action unavailable.');
                    if (response.status === 403) controls.hidden = true;
                    return;
                }
                accepted = true;
                setText(actionStatus, restart ? 'Restart requested. ' : 'Shutdown requested.');
                if (next) {
                    const link = document.createElement('a');
                    link.href = next;
                    link.textContent = 'Open ' + next;
                    link.rel = 'noreferrer';
                    actionStatus.append(link);
                }
            } catch {
                setText(actionStatus, 'Could not confirm the request. Check the server before retrying.');
            } finally {
                if (!accepted) {
                    controlling = false;
                    render();
                    if (document.activeElement === document.body && !controls.hidden && !button.disabled) {
                        button.focus();
                    }
                }
            }
        }
        for (const button of buttons) {
            button.addEventListener('click', () => void control(button));
        }

        async function save(value) {
            if (input.readOnly || saving) return;
            const restoreFocus = value === null && document.activeElement === undo;
            draft = false;
            invalid = false;
            inlineError = '';
            saving = true;
            input.readOnly = true;
            undo.disabled = true;
            for (const button of buttons) button.disabled = true;
            setStatus('Saving…', true);
            const previousVersion = broadcastVersion;
            try {
                const response = await fetch('/api/settings/web-port', {
                    method: 'PATCH',
                    headers: { ...headers, 'Content-Type': 'application/json' },
                    body: JSON.stringify({ port: value }),
                });
                const data = await response.json().catch(() => null);
                if (response.status === 403) apply({ ...confirmed, canEdit: false });
                if (!response.ok || !applyResponse(data?.web_port, previousVersion)) {
                    inlineError = data?.error || 'The port change could not be saved.';
                    setStatus('');
                } else {
                    setStatus(confirmed.pendingPort == null ? 'The pending port change was cleared.'
                        : `Port ${confirmed.pendingPort} is pending until the next restart.`);
                }
            } catch {
                inlineError = 'The port change could not be saved.';
                setStatus('');
            } finally {
                saving = false;
                render();
                if (restoreFocus && pending.hidden
                    && [document.body, undo].includes(document.activeElement)) input.focus();
            }
        }

        function commit() {
            if (!draft || input.readOnly || saving) return;
            const value = input.valueAsNumber;
            if (!/^\d+$/.test(input.value) || !input.validity.valid || !Number.isInteger(value)) {
                invalid = true;
                render();
                return;
            }
            if (value === (confirmed.pendingPort ?? confirmed.activePort)) {
                draft = false;
                render();
                return;
            }
            void save(value);
        }

        input.addEventListener('input', () => {
            draft = true;
            invalid = false;
            inlineError = '';
            setStatus('');
            render();
        });
        input.addEventListener('blur', event => {
            if (event.relatedTarget !== undo) commit();
        });
        input.addEventListener('keydown', event => {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            commit();
        });
        undo.addEventListener('click', () => { void save(null); });
        copy.addEventListener('click', async () => {
            if (confirmed?.pendingPort == null) return;
            try {
                await navigator.clipboard.writeText(newUrl.textContent);
                setStatus('Copied', true);
            } catch {
                inlineError = 'Could not copy the new address. Select and copy it from the notice.';
                render();
            }
        });
    }

    window.WebPortSettings = { setup, applyBroadcast };
})();
