import { showEvents } from './events.js';

const style = document.createElement('link');
style.rel = 'stylesheet';
style.href = new URL('./tools.css', import.meta.url);
document.head.append(style);

async function read(path) {
    const response = await window.Jobs.fetchJob(path, { headers: window.sessionHeaders(), cache: 'no-store' });
    if (!response.ok) throw new Error('Unavailable');
    return response.json();
}

export async function canClose(job) {
    if (!job) return false;
    if (!job.workflow || job.workflow.id === 'standard') return true;
    try {
        const workflow = await read(`/api/jobs/${job.id}/review`);
        return workflow.state === 'approved' && workflow.actions.includes('close');
    } catch {
        return false;
    }
}

export function createJobTools({ getJobs, getPeople, postJobAction, onUpdate }) {
    const dialog = document.createElement('dialog');
    dialog.className = 'job-tools';
    dialog.setAttribute('aria-labelledby', 'job-tools-title');
    document.body.append(dialog);
    let version = 0;
    let reviewing;
    let pending = false;
    const close = () => {
        reviewing = null;
        version++;
        dialog.close();
        dialog.replaceChildren();
    };
    dialog.oncancel = event => {
        event.preventDefault();
        if (!pending) close();
    };
    dialog.onkeydown = event => {
        if (event.key === 'Escape') event.stopPropagation();
    };

    function open(title, content, back = close, parent = 'Jobs') {
        const current = ++version;
        dialog.innerHTML = `<header><button type="button"></button><strong id="job-tools-title"></strong></header>
            <section></section><p role="alert"></p>`;
        const button = dialog.querySelector('button');
        button.textContent = '‹ ' + parent;
        button.onclick = back;
        dialog.querySelector('strong').textContent = title;
        const pane = dialog.querySelector('section');
        pane.innerHTML = content;
        if (!dialog.open) dialog.showModal();
        button.focus();
        dialog.scrollTop = 0;
        return { pane, current: () => dialog.open && version === current };
    }

    async function submit(view, path, data) {
        if (pending || !view.current()) return;
        pending = true;
        dialog.inert = true;
        try {
            const updated = await postJobAction(path, data);
            if (view.current()) close();
            if (window.Jobs.enabled) onUpdate(updated);
        } catch (error) {
            if (view.current()) dialog.querySelector('[role=alert]').textContent = error.message;
        } finally {
            pending = false;
            dialog.inert = false;
        }
    }

    function newJob() {
        const channel = window.activeChannel || 'general';
        const view = open('New Job', `<form>
            <label>Title<input name="title" required></label>
            <label>Assign to<select name="assignee" required></select></label>
            <fieldset><legend>Workflow</legend>
            <label><input name="workflow" type="radio" value="standard" checked> Standard v1 · Default
                <small>Keep current assignment and closing rules.</small></label>
            <label><input name="workflow" type="radio" value="independent_review"> Independent review v1
                <small>Someone other than the assignee must approve the work before it can close.</small></label>
            </fieldset>
            <label hidden>Reviewer<select name="reviewer"></select></label>
            <label><input type="checkbox" name="ui"> UI tag</label>
            <small></small><footer><button type="button">Cancel</button><button>Create Job</button></footer>
            </form>`);
        const form = view.pane.querySelector('form');
        const fields = form.elements;
        const people = [...getPeople()];
        const operator = window.username;
        if (operator && !people.some(p => p.name === operator)) people.push({ name: operator, label: operator });
        const options = except => people.filter(p => p.name !== except).map(p => new Option(p.label, p.name));
        fields.assignee.append(...options());
        function sync() {
            const review = fields.workflow.value === 'independent_review';
            const previous = fields.reviewer.value;
            fields.reviewer.replaceChildren(...options(fields.assignee.value));
            if ([...fields.reviewer.options].some(o => o.value === previous)) fields.reviewer.value = previous;
            fields.reviewer.parentElement.hidden = !review;
            fields.reviewer.required = review;
        }
        fields.assignee.onchange = sync;
        form.querySelector('fieldset').onchange = sync;
        sync();
        form.querySelector(':scope > small').textContent = '#' + channel + ' · This Job only. Existing Jobs keep their rules.';
        form.querySelector('button').onclick = close;
        fields.title.focus();
        form.onsubmit = event => {
            event.preventDefault();
            const title = fields.title.value.trim();
            if (!title) return fields.title.focus();
            const data = { channel, title, assignee: fields.assignee.value, workflow: fields.workflow.value };
            if (fields.reviewer.required) data.reviewer = fields.reviewer.value;
            if (fields.ui.checked) data.tags = ['UI'];
            submit(view, '/api/jobs', data);
        };
    }

    async function review(id, note = '') {
        const job = getJobs().find(item => item.id === id);
        if (!job || pending) return;
        reviewing = id;
        const view = open('Review', 'Loading…');
        const { pane } = view;
        const path = `/api/jobs/${id}/review`;
        try {
            const workflow = await read(path);
            if (!view.current()) return;
            pane.innerHTML = `<small></small><h2></h2><p></p><h3>Review history</h3><div></div>
                <label>Your decision<textarea placeholder="Add review notes"></textarea></label>
                <footer></footer><small>Closing requires approval and normal close permission.</small>`;
            pane.querySelector('small').textContent = 'Independent review v' + workflow.version + ' · #' + id + ' · #' + job.channel;
            pane.querySelector('h2').textContent = job.title;
            pane.querySelector('p').textContent = `Assignee: ${job.assignee} · Reviewer: ${workflow.reviewer} · ${workflow.state.replaceAll('_', ' ')}`;
            for (const entry of workflow.history || []) {
                const line = document.createElement('p');
                const time = entry.time ? new Date(entry.time * 1000).toLocaleString() : '';
                line.textContent = [entry.actor, entry.action.replaceAll('_', ' '), time, entry.note].filter(Boolean).join(' · ');
                pane.querySelector('div').append(line);
            }
            const input = pane.querySelector('textarea');
            input.value = note;
            const footer = pane.querySelector('footer');
            for (const [action, label] of Object.entries({
                request: 'Request review', request_changes: 'Request changes', approve: 'Approve work',
            })) {
                if (!workflow.actions?.includes(action)) continue;
                if (action === 'approve' && job.assignee === workflow.reviewer) continue;
                const button = document.createElement('button');
                button.textContent = label;
                button.onclick = () => submit(view, path, {
                    job_uid: job.uid, expected_version: job.lifecycle.version, action, note: input.value.trim(),
                });
                footer.append(button);
            }
            input.parentElement.hidden = !footer.childElementCount;
            if (!footer.childElementCount) footer.textContent = 'No review actions available.';
        } catch {
            if (view.current()) pane.textContent = 'Review unavailable. Reopen to retry.';
        }
    }

    function changed(action, id) {
        if (id !== reviewing) return;
        if (action === 'delete') close();
        else if (!pending) review(id, dialog.querySelector('textarea')?.value);
    }
    return { close, newJob, review, changed, events: () => showEvents(open, read) };
}
