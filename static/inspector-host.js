(() => {
    'use strict';

    const dialog = document.getElementById('object-inspector');
    const cancel = document.getElementById('stop-picking');
    const input = document.getElementById('input');
    const targets = [
        '.job-msg[data-msg-id][data-job-id]', '.message[data-id][data-channel]',
        '.sidebar-job-open[data-job-id]', '.job-card[data-id]',
        '.jobs-conv-header', '.channel-sidebar-row[data-channel]',
    ].join(',');
    let frame;
    let highlighted;

    function selection(row) {
        const { id, msgId, jobId, channel } = row.dataset;
        if (msgId != null) return { kind: 'Message', id: msgId, job: jobId };
        if (channel != null) return id != null
            ? { kind: 'Message', id, channel }
            : { kind: 'Channel', id: channel };
        return { kind: 'Job', id: jobId ?? id ?? row.querySelector('#job-detail-id')?.dataset.jobId };
    }

    function highlight(row) {
        highlighted?.classList.remove('inspector-target');
        highlighted = row;
        highlighted?.classList.add('inspector-target');
    }

    function stopPicking() {
        cancel.hidden = true;
        highlight(null);
    }

    function close() {
        dialog.close();
        frame?.remove();
        frame = null;
    }

    function open(params) {
        stopPicking();
        frame = document.createElement('iframe');
        frame.title = 'Inspect objects and attach context';
        frame.src = '/inspector/' + (params ? '?' + new URLSearchParams(params) : '');
        dialog.append(frame);
        dialog.showModal();
    }

    document.getElementById('inspect-object').onclick = () => open();
    document.getElementById('close-inspector').onclick = close;
    dialog.oncancel = close;
    document.getElementById('pick-object').onclick = () => {
        close();
        cancel.hidden = false;
        cancel.focus();
    };
    cancel.onclick = stopPicking;

    window.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || (!dialog.open && cancel.hidden)) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (dialog.open) close();
        else stopPicking();
    }, true);
    window.addEventListener('mouseover', event => {
        if (!cancel.hidden) highlight(event.target.closest(targets));
    }, true);
    function pick(event) {
        if (cancel.hidden) return;
        const row = event.target.closest(targets);
        if (!row) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        const params = selection(row);
        if (Object.values(params).every(Boolean)) open(params);
    }
    window.addEventListener('click', pick, true);
    window.addEventListener('contextmenu', pick, true);

    window.addEventListener('message', event => {
        if (!dialog.open || !frame || event.source !== frame.contentWindow ||
            event.origin !== location.origin) return;
        const { type, refs, request } = event.data ?? {};
        if (type === 'dtu-close') return close();
        if (type !== 'dtu-context' || !Array.isArray(refs) || !refs.length || refs.length > 100 ||
            typeof request !== 'string' || request.length > 16000 || request.includes('\0') ||
            !refs.every(ref => typeof ref === 'string' && ref.length <= 2048 &&
                /^[A-Za-z][\w.-]*:[^\s\x00-\x1f\x7f]+(?: \/ [\w.-]+)?$/u.test(ref)) ||
            input.disabled || input.readOnly) return;

        // Append to the draft without replacing selected text or triggering Send.
        const context = 'Object context: ' + [...new Set(refs)].join(', ');
        const text = [input.value, context, request].filter(Boolean).join('\n');
        if (input.maxLength >= 0 && text.length > input.maxLength) return;
        close();
        input.value = text;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.focus();
    });
})();
