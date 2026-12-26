function element(tag, text = '', id = '') {
    const node = document.createElement(tag);
    node.textContent = text;
    if (id) node.id = id;
    return node;
}

function button(id, label, click) {
    const node = element('button', label, id);
    node.type = 'button';
    node.onclick = click;
    return node;
}

function row(left, right) {
    const line = element('div');
    line.className = 'inspect-row';
    line.append(element('span', left), element('small', right));
    return line;
}

function section(parent, heading) {
    const part = element('section');
    part.append(element('h3', heading));
    parent.append(part);
    return part;
}

function statusLabel(status) {
    return ({ 'core.todo': 'To Do', 'core.active': 'Active', 'core.closed': 'Closed' })[status] ?? status;
}

function renderSnapshot(body, { summary, assignment, wait, actions }) {
    const info = element('section');
    info.append(row('#' + summary.id + '  /  #' + summary.channel, statusLabel(summary.status)),
        element('h2', summary.title));
    body.append(info);
    const by = assignment?.assigned_by;
    section(body, 'Assignment').append(row(assignment?.assignee || 'Unassigned',
        [assignment?.state, by && 'Assigned by ' + by].filter(Boolean).join(' · ')));
    const waiting = section(body, 'Waiting on');
    if (!wait) waiting.append('None');
    else if (wait.kind === 'job') waiting.append(row('#' + wait.job_id + '  ' + wait.title, statusLabel(wait.status)));
    else if (wait.kind === 'person') waiting.append(wait.name);
    else waiting.append(wait.kind === 'server_restart' ? 'Server restart' : 'Details unavailable');
    section(body, 'Your permissions').append(actions.join('  ·  ') || 'None',
        element('p', 'Use the thread to take action.'));
    const history = section(body, 'Recorded history');
    history.id = 'inspect-history';
    return history;
}

export function createInspector(currentId) {
    const thread = document.getElementById('jobs-conversation-view');
    const viewport = document.getElementById('jobs-conv-messages');
    const trigger = document.getElementById('job-inspect');
    const panel = element('section', '', 'job-inspector');
    panel.setAttribute('aria-label', 'Job inspector');
    const header = element('header');
    const back = button('inspect-back', '‹ Back to thread', () => close(true));
    const refresh = button('inspect-refresh', '↻ Refresh', () => load());
    header.append(back, element('small', 'Read only'), refresh);
    const body = element('div');
    body.setAttribute('aria-live', 'polite');
    panel.append(header, body);
    let request, top, history;

    function close(restore = false) {
        if (!panel.isConnected) return false;
        request?.abort();
        panel.remove();
        body.replaceChildren();
        history = null;
        thread.classList.remove('inspecting');
        document.body.classList.remove('inspecting-job');
        viewport.scrollTop = top;
        if (restore) {
            trigger.focus({ preventScroll: true });
            window.markJobRead(currentId());
        }
        return true;
    }

    trigger.onclick = () => {
        if (!window.Jobs.enabled || !currentId()) return;
        top = viewport.scrollTop;
        thread.classList.add('inspecting');
        document.body.classList.add('inspecting-job');
        thread.after(panel);
        back.focus();
        load();
    };

    async function load(cursor) {
        request?.abort();
        request = new AbortController();
        const { signal } = request;
        const id = currentId();
        if (!cursor) {
            history = null;
            body.replaceChildren();
            body.scrollTop = 0;
        }
        const loading = element('p', 'Loading…');
        body.append(loading);
        const valid = () => !signal.aborted && currentId() === id && window.Jobs.enabled;
        try {
            const query = cursor ? '?cursor=' + encodeURIComponent(cursor) : '';
            const response = await window.Jobs.fetchJob('/api/jobs/' + id + '/inspect' + query,
                { signal, cache: 'no-store', headers: window.sessionHeaders() });
            if (!valid()) return;
            if (!response.ok) {
                if ([401, 403, 404, 409].includes(response.status)) {
                    history = null;
                    body.replaceChildren(element('p', response.status === 409
                        ? 'History changed. Refresh to continue.' : 'Details unavailable'));
                    refresh.focus();
                    return;
                }
                throw new Error();
            }
            const data = await response.json();
            if (!valid()) return;
            loading.remove();
            if (!cursor) history = renderSnapshot(body, data);
            if (!cursor && !data.history.length) history.append('No recorded events');
            for (const event of data.history) {
                const time = event.time == null ? '' : new Date(event.time * 1000).toLocaleString();
                history.append(row('•  ' + [event.actor, event.label].filter(Boolean).join(' '), time));
            }
            if (data.next_cursor) {
                const older = button('inspect-older', 'Older events', () => {
                    older.remove();
                    load(data.next_cursor);
                });
                body.append(older);
                if (cursor) older.focus({ preventScroll: true });
            } else if (cursor) refresh.focus();
        } catch {
            if (!valid()) return;
            history = null;
            body.replaceChildren(element('p', 'Could not load Job details.'),
                button('inspect-retry', 'Retry', () => { refresh.focus(); load(); }));
        }
    }
    return close;
}
