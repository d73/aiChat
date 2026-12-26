const requestText = 'Require independent review for new UI Jobs. Escalate after 30 minutes and show overdue reviews.';

function node(tag, text) {
    const el = document.createElement(tag);
    el.textContent = text;
    return el;
}

function button(label, action) {
    const el = node('button', label);
    el.type = 'button';
    el.onclick = action;
    return el;
}

export function openCustomization(channel) {
    if (!window.Jobs.enabled || document.getElementById('job-customization')) return;
    if (!document.getElementById('customization-style')) {
        const style = document.createElement('link');
        style.rel = 'stylesheet';
        style.id = 'customization-style';
        style.href = new URL('./customization.css', import.meta.url);
        document.head.append(style);
    }
    const dialog = document.createElement('dialog');
    dialog.id = 'job-customization';
    dialog.setAttribute('aria-label', 'Customize Jobs');
    const header = node('header', '#' + channel + ' / Customize Jobs');
    header.append(button('Close', () => dialog.close()));
    const body = document.createElement('section');
    body.setAttribute('aria-live', 'polite');
    body.tabIndex = -1;
    dialog.append(header, body);
    document.body.append(dialog);
    const controller = new AbortController();
    dialog.onclose = () => {
        controller.abort();
        dialog.remove();
    };
    dialog.showModal();
    send('preview');

    function row(label, value) {
        const line = node('div', '');
        line.append(node('strong', label), node('span', value));
        body.append(line);
    }

    function fail(message) {
        body.replaceChildren(node('p', message), button('Refresh preview', () => send('preview')));
        body.focus();
    }

    async function send(action, version) {
        if (!dialog.open || !window.Jobs.enabled || channel !== activeChannel) {
            dialog.close();
            return;
        }
        body.replaceChildren(node('p', 'Checking test room…'));
        body.focus();
        try {
            const response = await window.Jobs.fetchJob('/api/jobs/customization', {
                method: 'POST',
                headers: window.sessionHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ channel, action, version, text: action === 'preview' ? requestText : undefined }),
                signal: controller.signal,
            });
            if (!dialog.open) return;
            if (response.status === 409) return fail('The rules changed. Review the latest version.');
            if ([401, 403].includes(response.status)) return fail('You do not have access to this action.');
            if (!response.ok) return fail('Customization is unavailable in this channel.');
            const data = await response.json();
            if (!dialog.open || channel !== activeChannel || !window.Jobs.enabled) return dialog.close();
            const write = action === 'activate' || action === 'undo';
            if (data.channel !== channel || data.tag !== 'UI' || data.minutes !== 30 ||
                data.existing_changed !== 0 || typeof data.active !== 'boolean' ||
                !Number.isSafeInteger(data.version) || (version !== undefined &&
                (data.version !== version + Number(write) ||
                 data.active !== ['activate', 'preview_undo'].includes(action)))) {
                return fail('The scope or version changed. Check the preview again.');
            }
            render(action, data);
        } catch {
            if (dialog.open) fail('Could not confirm the current rules. Refresh before trying again.');
        }
    }

    function render(action, data) {
        const { active, version, simulation } = data;
        const undoing = action === 'preview_undo';
        const simulated = action === 'simulate';
        body.replaceChildren(node('small', 'Test room · You'), node('p', requestText));
        if (action === 'undo') body.append(node('p', 'Previous rules restored for new Jobs.'));
        body.append(node('h3', active ? 'UI review v' + version + ' · Active' : 'Preview · No changes yet'));
        row('Applies to', 'New Jobs tagged UI in #' + channel);
        row('Existing Jobs', '0 changed');
        row('Close Job', 'Requires independent approval');
        if (data.reviewer) row('Reviewer', data.reviewer);
        row('After 30 min', 'Notify the assigner once');
        row('Reviews', 'Overdue filter');
        body.append(node('p', 'Other channels and untagged Jobs keep their rules.'));
        if (simulated) {
            body.append(node('h3', 'Simulation · Sample Job'));
            if (!Array.isArray(simulation) || simulation.length !== 3 ||
                !simulation.every((sample, i) => sample.minute === [0, 29, 30][i] &&
                    sample.can_close === false && sample.overdue === (i === 2) &&
                    sample.alerts === Number(i === 2))) {
                return fail('Simulation does not match the preview. Activation unavailable.');
            }
            row('Assignee tries to close', 'Blocked');
            for (const sample of simulation.slice(1)) {
                row('Waiting ' + sample.minute + ' min', sample.overdue ? 'Overdue · 1 alert' : 'No alert');
            }
            body.append(node('p', 'Confirm scope for new UI Jobs in this test room.'));
        } else if (active) {
            body.append(node('p', 'Undo restores previous rules for new Jobs. Existing Jobs retain their rules, replies, approvals and history.'));
        } else {
            body.append(node('p', 'Simulation uses a sample Job. No messages are sent.'));
        }
        const next = active ? (undoing ? 'undo' : 'preview_undo') : (simulated ? 'activate' : 'simulate');
        const labels = { simulate: 'Simulate 30 minutes', activate: 'Approve & activate',
            preview_undo: 'Preview undo', undo: 'Confirm undo' };
        const proceed = button(labels[next], () => send(next, version));
        if (['activate', 'undo'].includes(next) && data.can_activate !== true) {
            proceed.disabled = true;
            body.append(node('p', 'Only an authorized approver can change these rules.'));
        }
        const footer = node('footer', '');
        footer.append(button('Cancel', () => dialog.close()), proceed);
        body.append(footer);
        body.scrollTop = 0;
        body.focus();
    }
}
