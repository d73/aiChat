const icons = {
    person: '<circle cx="12" cy="8" r="3"/><path d="M5 21v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2"/>',
    job: '<path d="M10 13a5 5 0 0 0 7.1.5l3-3a5 5 0 0 0-7.1-7.1l-1.7 1.7m2.7 6a5 5 0 0 0-7.1-.5l-3 3a5 5 0 0 0 7.1 7.1l1.7-1.7"/>',
    restart: '<path d="M4 5v6h6M4 11a8 8 0 1 1 1 6"/>',
    warning: '<path d="m10.3 4.8-7.9 14A1.5 1.5 0 0 0 3.7 21h16.6a1.5 1.5 0 0 0 1.3-2.2l-7.9-14a2 2 0 0 0-3.4 0ZM12 9v4m0 4h.01"/>',
};

const restartHint = 'Clears automatically when the next server starts successfully and is ready, then wakes the assignee.';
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

export function waitingSelection(job, people, jobs) {
    const wait = job.wait_target;
    if (wait?.kind === 'server_restart') {
        return { value: 'restart', label: 'Server restart', description: restartHint };
    }
    if (wait?.kind === 'job') {
        const target = readableTarget(jobs, wait.job_id);
        const warning = wait.status === 'cancelled' || wait.status === 'deleted';
        const label = target ? `Job #${target.id}` : 'Job';
        const description = warning
            ? `The target Job was ${wait.status}. Review and update Waiting on.`
            : target ? `${target.title}. Clears when completed.` : 'Target Job details are unavailable.';
        return {
            value: warning ? null : `job:${wait.job_id}`,
            label: warning ? `${label} (${wait.status})` : label,
            description, warning,
        };
    }
    return {
        value: job.waiting_on ? `person:${job.waiting_on}` : '',
        label: people.find(({ name }) => name === job.waiting_on)?.label || job.waiting_on || '—',
    };
}

export function waitingOptions(job, people, jobs) {
    const byId = new Map(jobs.map(item => [item.id, item]));
    const options = [{ value: '', label: '—', description: 'Clear Waiting On', body: { waiting_on: null } }];
    for (const { name, label } of people) {
        options.push({ value: `person:${name}`, label, group: 'Agents', body: { waiting_on: name } });
    }
    for (const target of [...jobs].sort((a, b) => a.id - b.id)) {
        const reason = ineligibleReason(job, target, byId);
        options.push({
            value: `job:${target.id}`,
            label: `#${target.id} ${target.title}`,
            group: 'Jobs',
            description: reason || 'Clears when the target Job completes.',
            disabled: Boolean(reason),
            body: { wait_target: { kind: 'job', job_id: target.id } },
        });
    }
    options.push({
        value: 'restart', label: 'Wait for next server restart', group: 'Server restart',
        description: restartHint, body: { wait_target: { kind: 'server_restart' } },
    });
    return options;
}
