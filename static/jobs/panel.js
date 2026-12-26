const pending = job => job.status !== 'archived' &&
    job.workflow?.id === 'independent_review' && job.workflow.state === 'awaiting_review';

function requested(job) {
    const value = Number(job.workflow?.requested_at);
    return Number.isFinite(value) && value > 0 ? value : Infinity;
}

const views = {
    list: [
        { key: 'all', label: 'All Jobs', match: () => true },
        { key: 'reviews', label: 'Reviews', match: pending, heading: 'Waiting for review · Review age ↓',
            compare: (a, b) => requested(a) - requested(b) || a.id - b.id },
        { key: 'closed', label: 'Closed', match: job => job.status === 'archived' },
    ],
    detail: [
        job => job.workflow?.id === 'independent_review'
            ? 'Independent review / V' + job.workflow.version : 'Standard',
        job => [job.assignee, job.workflow?.reviewer].filter(Boolean).join(' → '),
    ],
    // Reuse the controls that already enforce command permissions and preserve drafts.
    editor: [
        ['Title', 'jobs-conv-title'], ['State', 'job-detail-state'],
        ['Assignee', 'job-detail-assignee'], ['Waiting on', 'job-waiting-toggle'],
    ],
};

function node(tag, text = '', id = '') {
    const el = document.createElement(tag);
    el.textContent = text;
    if (id) el.id = id;
    return el;
}

function button(label, action, id) {
    const el = node('button', label, id);
    el.type = 'button';
    el.onclick = action;
    return el;
}

function tick(age) {
    const minutes = Math.max(0, Math.floor((Date.now() / 1000 - Number(age.dataset.since)) / 60));
    age.textContent = minutes + ' min';
}

function appendAge(parent, job) {
    if (!pending(job)) return;
    const age = node('span', 'Age unavailable');
    age.className = 'review-age';
    if (Number.isFinite(requested(job))) {
        age.dataset.since = requested(job);
        tick(age);
    }
    parent.append(age);
}

export function createPanel(render) {
    let mode = 'classic';
    let selected = views.list[0];
    const list = document.getElementById('jobs-list');
    const controls = node('div', '', 'jobs-view-controls');
    const search = node('input', '', 'jobs-panel-search');
    search.type = 'search';
    search.placeholder = 'Search title or Job number…';
    search.setAttribute('aria-label', 'Search title or Job number');
    search.oninput = render;
    const tabs = views.list.map(view => button(view.label, () => {
        selected = view;
        render();
        list.scrollTop = 0;
    }, 'jobs-' + view.key));
    const overdue = button('Overdue', () => {
        overdue.setAttribute('aria-pressed', String(overdue.getAttribute('aria-pressed') !== 'true'));
        render();
    }, 'jobs-overdue');
    overdue.setAttribute('aria-pressed', 'false');
    controls.append(...tabs, overdue, search);
    if (typeof window.Jobs?.customize === 'function') {
        const customize = button('Customize Jobs', () => window.Jobs.customize(), 'jobs-customize');
        customize.hidden = !window.Jobs.customizationEnabled;
        document.getElementById('jobs-panel-tools').append(customize);
    }
    list.before(controls);

    const detail = node('div', '', 'jobs-panel-detail');
    const summary = node('span');
    const tools = document.getElementById('jobs-detail-tools');
    tools.before(detail);
    const editor = node('div', '', 'jobs-panel-editor');
    editor.hidden = true;
    const edit = button('Edit', () => {
        editor.hidden = !editor.hidden;
        edit.setAttribute('aria-expanded', String(!editor.hidden));
    }, 'jobs-panel-edit');
    edit.setAttribute('aria-controls', editor.id);
    edit.setAttribute('aria-expanded', 'false');
    for (const [label, id] of views.editor) {
        editor.append(button(label, () => {
            if (!editor.hidden) edit.click();
            const field = document.getElementById(id);
            field.focus();
            field.click();
        }));
    }

    const footer = node('div', '', 'jobs-panel-footer');
    const name = node('span');
    const switches = ['jobs-panel-switch', 'jobs-detail-switch'].map(id => {
        const toggle = button('', () => setMode(mode === 'new' ? 'classic' : 'new'), id);
        // Pointer switches must not blur (and commit) an in-progress title edit.
        toggle.onmousedown = event => event.preventDefault();
        return toggle;
    });
    footer.append(name, switches[0]);
    list.after(footer);
    detail.append(summary, edit, switches[1], editor);

    function sync() {
        const classic = mode === 'classic';
        document.body.classList.toggle('jobs-new-panel', !classic);
        summary.hidden = edit.hidden = classic;
        if (classic && !editor.hidden) edit.click();
        name.textContent = classic ? 'Classic panel' : 'New panel';
        for (const toggle of switches) toggle.textContent = classic ? 'Switch to new panel' : 'Switch to classic';
    }

    function setMode(next) {
        if (!['classic', 'new'].includes(next) || mode === next) return;
        const focus = document.activeElement;
        mode = next;
        sync();
        render();
        if (controls.hidden && controls.contains(focus)) switches[0].focus();
        if (focus === edit || editor.contains(focus)) switches[1].focus();
    }

    function showDetail(job) {
        if (summary.dataset.id !== String(job.id) && !editor.hidden) edit.click();
        summary.dataset.id = job.id;
        summary.textContent = views.detail.map(field => field(job)).filter(Boolean).join(' · ');
        appendAge(summary, job);
    }

    function project(source) {
        const query = search.value.trim().toLowerCase();
        const filtered = selected.key !== 'all' || !!query;
        // Keep active filters visible and reversible on the classic board.
        controls.hidden = mode === 'classic' && !filtered;
        if (controls.hidden) return null;
        overdue.hidden = selected.key !== 'reviews';
        const matches = query ? source.filter(job => job.title?.toLowerCase().includes(query)
            || String(job.id) === query.replace(/^#/, '')) : source;
        tabs.forEach((tab, index) => {
            const view = views.list[index];
            tab.setAttribute('aria-pressed', String(selected === view));
            if (view.key === 'reviews') tab.textContent = 'Reviews (' + matches.filter(pending).length + ')';
        });
        const onlyOverdue = !overdue.hidden && overdue.getAttribute('aria-pressed') === 'true';
        return {
            filtered,
            items: matches.filter(job => selected.match(job) && (!onlyOverdue || job.workflow.overdue === true)),
            queue: mode === 'new' && selected.heading && { key: selected.key, label: selected.heading,
                items: [], readOnly: true, compare: selected.compare },
        };
    }

    function decorate(card, job) {
        if (mode === 'classic' || !pending(job)) return;
        const reviewer = node('div', 'Reviewer ' + (job.workflow.reviewer || 'unassigned'));
        reviewer.className = 'job-review-line';
        appendAge(reviewer, job);
        card.append(reviewer);
    }

    sync();
    project([]);
    setInterval(() => {
        if (mode === 'new' && !document.hidden) document.querySelectorAll('.review-age[data-since]').forEach(tick);
    }, 30000);
    window.JobsPanel = { get mode() { return mode; }, setMode, showDetail };
    return { project, decorate };
}
