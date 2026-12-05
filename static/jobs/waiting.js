const icons = {
    person: '<circle cx="12" cy="8" r="3"/><path d="M5 21v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2"/>',
    job: '<path d="M10 13a5 5 0 0 0 7.1.5l3-3a5 5 0 0 0-7.1-7.1l-1.7 1.7m2.7 6a5 5 0 0 0-7.1-.5l-3 3a5 5 0 0 0 7.1 7.1l1.7-1.7"/>',
    restart: '<path d="M4 5v6h6M4 11a8 8 0 1 1 1 6"/>',
    warning: '<path d="m10.3 4.8-7.9 14A1.5 1.5 0 0 0 3.7 21h16.6a1.5 1.5 0 0 0 1.3-2.2l-7.9-14a2 2 0 0 0-3.4 0ZM12 9v4m0 4h.01"/>',
};

const restartHint = 'Clears automatically when the next server starts successfully and is ready, then wakes the assignee.';
const modeHints = {
    person: 'Wait for a person to act.',
    job: 'Clears when the target Job completes.',
    restart: 'Server restart',
};

function icon(kind) {
    return `<svg class="job-wait-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[kind]}</svg>`;
}

export function jobIsActive(job) {
    return (job?.lifecycle?.core_id ?? (job?.status === 'done' ? 'core.active' : '')) === 'core.active';
}

function jobIsClosed(job) {
    return job.lifecycle?.core_id === 'core.closed' || job.status === 'archived';
}

function readableTarget(jobs, id) {
    return Number.isSafeInteger(id) && id > 0 ? jobs.find(job => job.id === id) : undefined;
}

export function typedWaitBadge(wait, jobs) {
    let kind, label, name, description, destination;
    if (wait.kind === 'server_restart') {
        kind = 'restart';
        label = 'Server restart';
        name = 'Waiting on server restart';
        description = restartHint;
    } else if (wait.kind === 'job') {
        const target = readableTarget(jobs, wait.job_id);
        const targetLabel = target ? `Job #${target.id}` : 'Job';
        const unavailable = wait.status === 'cancelled' || wait.status === 'deleted';
        kind = unavailable ? 'warning' : 'job';
        label = unavailable ? `${targetLabel} (${wait.status})` : targetLabel;
        name = `Waiting on ${label}`;
        if (unavailable) {
            description = `The target Job was ${wait.status}. Review and update Waiting on.`;
        } else if (target && !jobIsClosed(target) && wait.status === 'waiting') {
            destination = target.id;
            description = `${target.title}. Open target Job. Clears when completed.`;
        } else {
            description = 'Target Job details are unavailable.';
        }
    } else {
        return '';
    }
    const escapeAttribute = value => window.escapeHtml(value).replaceAll('"', '&quot;');
    const content = `${icon(kind)}${label}`;
    const attributes = `class="job-assignment job-waiting-on job-wait-badge job-wait-${kind}" aria-label="${escapeAttribute(name)}" aria-description="${escapeAttribute(description)}" data-wait-tooltip="${escapeAttribute(description)}"`;
    if (destination) {
        return `<a ${attributes} href="?job=${destination}" data-wait-job="${destination}">${content}<span aria-hidden="true">↗</span></a>`;
    }
    return `<span ${attributes} role="img" tabindex="0">${content}</span>`;
}

export function openWaitTarget(event, openJobConversation) {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
        event.stopPropagation();
        return;
    }
    event.preventDefault();
    event.stopPropagation();
    openJobConversation(Number(event.currentTarget.dataset.waitJob));
}

function ineligibleReason(source, candidate, byId) {
    if (candidate.id === source.id) return 'This Job';
    if (jobIsClosed(candidate)) return 'Closed';
    const visited = new Set([source.id]);
    let target = candidate;
    while (target) {
        if (visited.has(target.id)) return 'Would create a cycle';
        if (visited.size > 50) return 'Wait chain is too long';
        visited.add(target.id);
        const wait = target.wait_target;
        target = wait?.kind === 'job' && wait.status === 'waiting' ? byId.get(wait.job_id) : undefined;
    }
    return '';
}

export function createWaitingPicker({
    getJobs, getActiveJob, getJobRecipientOptions, renderBadge, openJobConversation, applyUpdate,
}) {
    const root = document.getElementById('job-waiting-controls');
    if (!root) return null;
    const badge = root.querySelector('.job-waiting-current');
    const toggle = root.querySelector('#job-waiting-toggle');
    const picker = root.querySelector('#job-waiting-picker');
    const modes = [...picker.querySelectorAll('[data-wait-mode]')];
    const sections = [...picker.querySelectorAll('[data-wait-section]')];
    const people = picker.querySelector('#job-wait-person');
    const filter = picker.querySelector('#job-wait-filter');
    const results = picker.querySelector('.job-wait-results');
    const clear = picker.querySelector('.job-wait-clear');
    const feedback = picker.querySelector('[role="alert"]');
    const modeHint = picker.querySelector('.job-wait-mode-hint');
    const restart = picker.querySelector('.job-wait-restart-action');
    restart.insertAdjacentHTML('afterbegin', icon('restart'));
    picker.querySelector('#job-wait-restart-hint').textContent = restartHint;
    for (const button of modes) {
        const kind = button.dataset.waitMode;
        button.insertAdjacentHTML('afterbegin', icon(kind));
        button.setAttribute('aria-description', kind === 'restart' ? restartHint : modeHints[kind]);
        button.addEventListener('focus', showModeHint);
        button.addEventListener('blur', () => queueMicrotask(showModeHint));
        button.addEventListener('pointerenter', showModeHint);
        button.addEventListener('pointerleave', showModeHint);
    }
    let pending = null;
    let mode = 'person';

    function showModeHint() {
        const button = modes.find(item => item.matches(':focus-visible')) || modes.find(item => item.matches(':hover'));
        modeHint.hidden = !button;
        modeHint.textContent = button ? modeHints[button.dataset.waitMode] : '';
    }

    function close(restoreFocus = false) {
        if (picker.hidden) return false;
        picker.hidden = true;
        modeHint.hidden = true;
        toggle.setAttribute('aria-expanded', 'false');
        if (restoreFocus) toggle.focus();
        return true;
    }

    function renderJobs() {
        const source = getActiveJob();
        if (!source) return;
        const jobs = getJobs();
        const byId = new Map(jobs.map(job => [job.id, job]));
        const query = filter.value.trim().toLowerCase();
        const focused = results.contains(document.activeElement) ? document.activeElement.dataset.candidateId : undefined;
        const visible = jobs.filter(job => (`#${job.id} ${job.title}`).toLowerCase().includes(query))
            .sort((a, b) => b.id - a.id);
        results.replaceChildren();
        for (const job of visible) {
            const reason = ineligibleReason(source, job, byId);
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'job-wait-candidate';
            button.dataset.candidateId = job.id;
            const label = document.createElement('span');
            label.textContent = `#${job.id} ${job.title}`;
            const hint = document.createElement('span');
            hint.className = 'job-wait-candidate-hint';
            hint.textContent = reason || (jobIsActive(job) ? 'Active' : 'To Do');
            button.append(label, hint);
            if (reason) button.setAttribute('aria-disabled', 'true');
            else button.onclick = () => submit({ wait_target: { kind: 'job', job_id: job.id } });
            results.append(button);
            if (focused === String(job.id)) button.focus({ preventScroll: true });
        }
        if (!visible.length) {
            const empty = document.createElement('div');
            empty.className = 'job-wait-empty';
            empty.textContent = 'No matching Jobs.';
            results.append(empty);
        }
    }

    function render() {
        const job = getActiveJob();
        root.hidden = !jobIsActive(job) || !(window.SESSION_TOKEN || job.wait_target || job.waiting_on);
        if (root.hidden) {
            close();
            return;
        }
        const markup = renderBadge(job);
        if (badge.dataset.markup !== markup) {
            const focused = badge.contains(document.activeElement);
            badge.innerHTML = markup;
            badge.dataset.markup = markup;
            const link = badge.querySelector('[data-wait-job]');
            if (link) link.onclick = event => openWaitTarget(event, openJobConversation);
            const person = badge.querySelector('.job-mention-chip');
            if (person) person.onclick = () => openJobConversation(job.id, person.dataset.mentionTarget);
            if (focused) (badge.firstElementChild || toggle).focus({ preventScroll: true });
        }
        toggle.hidden = !window.SESSION_TOKEN;
        if (toggle.hidden) close();
        clear.disabled = !(job.waiting_on || job.wait_target);
        if (!picker.hidden && mode === 'job') renderJobs();
    }

    function selectMode(next) {
        mode = next;
        for (const button of modes) button.setAttribute('aria-pressed', String(button.dataset.waitMode === mode));
        for (const section of sections) section.hidden = section.dataset.waitSection !== mode;
        if (mode === 'job') renderJobs();
    }

    async function submit(body) {
        const job = getActiveJob();
        if (!jobIsActive(job) || pending) return;
        const request = { jobId: job.id };
        pending = request;
        feedback.textContent = '';
        picker.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(`/api/jobs/${job.id}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify(body),
            });
            await window.requireOk(response);
            applyUpdate(job, await response.json());
            if (getActiveJob()?.id === request.jobId) close(true);
        } catch (error) {
            if (getActiveJob()?.id === request.jobId && !picker.hidden) feedback.textContent = error.message;
        } finally {
            pending = null;
            picker.removeAttribute('aria-busy');
        }
    }

    toggle.onclick = () => {
        if (close(true)) return;
        const job = getActiveJob();
        const options = new Map(getJobRecipientOptions().map(({ name, label }) => [name, label]));
        if (window.username) options.set(window.username, window.username);
        if (job.waiting_on && !options.has(job.waiting_on)) options.set(job.waiting_on, job.waiting_on);
        const collator = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
        const sortedOptions = [...options].sort(([nameA, labelA], [nameB, labelB]) =>
            collator.compare(labelA, labelB) || collator.compare(nameA, nameB));
        people.replaceChildren(new Option('Choose a person', ''));
        for (const [name, label] of sortedOptions) people.add(new Option(label, name));
        people.value = job.waiting_on || '';
        personAction.disabled = !people.value;
        feedback.textContent = '';
        filter.value = '';
        picker.hidden = false;
        toggle.setAttribute('aria-expanded', 'true');
        const initialMode = job.wait_target?.kind === 'server_restart' ? 'restart' : job.wait_target?.kind || 'person';
        selectMode(initialMode);
        modes.find(button => button.dataset.waitMode === mode)?.focus();
    };
    for (const button of modes) {
        button.onclick = () => {
            selectMode(button.dataset.waitMode);
            showModeHint();
        };
    }
    filter.oninput = renderJobs;
    const personAction = picker.querySelector('.job-wait-person-action');
    people.onchange = () => { personAction.disabled = !people.value; };
    personAction.onclick = () => submit({ waiting_on: people.value });
    clear.onclick = () => submit({ waiting_on: null });
    restart.onclick = () => submit({ wait_target: { kind: 'server_restart' } });
    return { render, close };
}
