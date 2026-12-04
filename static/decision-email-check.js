(() => {
    'use strict';

    const field = document.getElementById('decision-email-check');
    const section = field.closest('details');
    const input = document.getElementById('decision-email-check-minutes');
    const status = document.getElementById('decision-email-check-status');
    const help = document.getElementById('decision-email-check-help');
    const error = document.getElementById('decision-email-check-error');
    const editableHelp = help.textContent;
    const invalidMessage = 'Enter a positive whole number of minutes (1 or more).';
    const failedMessage = 'Could not save the interval. Try again.';
    const maxMinutes = Math.floor(Number.MAX_SAFE_INTEGER / 60);
    let confirmed = null;
    let draft = false;
    let saving = false;
    let loading = false;
    let invalid = false;
    let problem = '';

    function apply(data) {
        const state = data?.decision_email_reply_check;
        if (!Number.isFinite(state?.effective_seconds) || state.effective_seconds <= 0
            || typeof state.can_edit !== 'boolean') return false;
        confirmed = state;
        if (!confirmed.can_edit) draft = false;
        return true;
    }

    function render() {
        const seconds = confirmed?.effective_seconds;
        const wholeMinutes = seconds % 60 === 0;
        // Keep a second-based legacy value visible without putting a rounded value in the editor.
        const interval = wholeMinutes ? `${seconds / 60} min` : `${seconds} sec`;
        input.readOnly = !confirmed?.can_edit || loading || saving;
        input.placeholder = confirmed?.can_edit && !wholeMinutes ? 'Whole minutes' : '';
        if (!draft) input.value = confirmed?.saved_minutes ?? (wholeMinutes ? String(seconds / 60) : '');
        input.setAttribute('aria-invalid', String(invalid));
        input.setAttribute('aria-busy', String(saving));
        const active = Boolean(confirmed && !problem && !saving);
        const statusText = confirmed
            ? (saving ? 'Saving…' : active ? `Every ${interval}` : `Active: ${interval}`)
            : (loading ? 'Loading…' : 'Unavailable');
        if (status.textContent !== statusText) status.textContent = statusText;
        status.dataset.active = String(active);
        const helpText = confirmed?.can_edit
            ? `${editableHelp} Saves on Enter or when you leave the field.`
            : confirmed ? 'Only the room operator can edit this interval.' : editableHelp;
        if (help.textContent !== helpText) help.textContent = helpText;
        const errorText = !problem ? '' : invalid
            ? `${problem} Previous setting (${interval}) stays active until fixed.`
            : `${problem} Last confirmed interval: ${interval}.`;
        error.hidden = !errorText;
        if (error.textContent !== errorText) error.textContent = errorText;
    }

    function headers() {
        return { 'X-Session-Token': window.__SESSION_TOKEN__ || '' };
    }

    async function load() {
        if (!section.open || loading || saving) return;
        loading = true;
        render();
        try {
            const response = await fetch('/api/settings', {
                headers: headers(), cache: 'no-store', signal: AbortSignal.timeout(10000),
            });
            if (response.ok) apply(await response.json());
        } catch {
            // Keep the last confirmed value visible if a refresh fails.
        } finally {
            loading = false;
            render();
        }
    }

    async function commit() {
        if (!draft || input.readOnly) return;
        const value = input.value.trim();
        const minutes = Number(value);
        if (!/^[0-9]+$/.test(value) || !Number.isSafeInteger(minutes) || minutes < 1 || minutes > maxMinutes) {
            invalid = true;
            problem = invalidMessage;
            render();
            return;
        }
        if (minutes === confirmed.saved_minutes) {
            draft = false;
            render();
            return;
        }

        saving = true;
        invalid = false;
        problem = '';
        render();
        try {
            const response = await fetch('/api/settings/decision-email-reply-check', {
                method: 'POST',
                headers: { ...headers(), 'Content-Type': 'application/json' },
                body: JSON.stringify({ minutes }),
                signal: AbortSignal.timeout(10000),
            });
            if (response.status === 403) {
                confirmed = { ...confirmed, can_edit: false };
                draft = false;
                problem = 'Only the room operator can save the interval.';
            } else if (response.ok && apply(await response.json())) {
                draft = false;
            } else {
                const result = response.ok ? null : await response.json().catch(() => null);
                invalid = result?.code === 'invalid_minutes';
                problem = invalid ? invalidMessage : failedMessage;
            }
        } catch {
            problem = failedMessage;
        } finally {
            saving = false;
            render();
        }
    }

    input.addEventListener('input', () => {
        draft = true;
        invalid = false;
        problem = '';
        render();
    });
    input.addEventListener('blur', commit);
    input.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        void commit();
    });
    section.addEventListener('toggle', load);
    if (section.open) void load();
})();
