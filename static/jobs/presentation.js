import { jobIsActive, typedWaitBadge } from './waiting.js';

// Plugin workflow data is keyed by Job UID so stale rows cannot affect a reused ID.
export const jobPipelineLabels = new Map([
    ['scoping', 'Scoping'],
    ['awaiting_approval', 'Awaiting approval'],
    ['active_coding', 'Active coding'],
    ['in_review', 'In review'],
    ['done', 'Done'],
]);
const manualJobFilters = { open: 'scoping', done: 'active_coding', archived: 'done' };
export const manualJobStatuses = new Map(Object.entries(manualJobFilters).map(([status, filter]) => [filter, status]));
const jobAssignmentRoles = new Map([
    ['code', 'Coding'], ['review', 'Review'], ['spec', 'Spec'], ['spec-review', 'Spec review'],
]);

export function createJobPresentation(renderJobsList) {
    const jobPresentations = new Map();

    function registerJobPresentation(id, stages) {
        const presentation = { stages: new Map(Object.entries(stages)), rows: new Map() };
        jobPresentations.set(id, presentation);
        renderJobsList();
        return (rows, status) => {
            if (status?.kind === 'workflow-coordinator' && status.pluginId === id) {
                presentation.online = status.online === true;
            }
            const next = new Map(rows.filter(row => row.uid).map(row => {
                const assignments = row.assignments;
                const current = presentation.online !== false && Array.isArray(assignments)
                    && assignments.every(assignment => typeof assignment?.name === 'string' && assignment.name.trim()
                        && typeof assignment.task === 'string' && jobAssignmentRoles.has(assignment.role)
                        && ['reserved', 'busy'].includes(assignment.state));
                return [row.uid, {
                    stage: row.stage, attention: row.attention,
                    assignments: current ? assignments.map(({ name, role, task, state }) => ({ name, role, task, state })) : null,
                }];
            }));
            if (next.size === presentation.rows.size && [...next].every(([uid, row]) => {
                const prior = presentation.rows.get(uid);
                return prior?.stage === row.stage && prior?.attention === row.attention
                    && JSON.stringify(prior?.assignments) === JSON.stringify(row.assignments);
            })) return;
            presentation.rows = next;
            renderJobsList();
        };
    }

    function jobPresentation(job) {
        const flagged = job.lifecycle?.flags?.includes('attention') ?? false;
        for (const presentation of jobPresentations.values()) {
            const row = presentation.rows.get(job.uid);
            if (!row || !presentation.stages.has(row.stage)) continue;
            const filter = row.stage;
            if (jobPipelineLabels.has(filter)) {
                return { filter, workflow: true, attention: Boolean(row.attention) || flagged, assignments: row.assignments };
            }
        }
        return { filter: manualJobFilters[job.status], workflow: false, attention: false };
    }

    return {
        register: registerJobPresentation,
        forJob: jobPresentation,
        hasPlugins: () => jobPresentations.size > 0,
    };
}

function jobMentionChip(prefix, nameLabel, classes, name, normalizeRecipient) {
    const target = normalizeRecipient(name);
    const escape = window.escapeHtml;
    const content = `<span class="job-role">${prefix}: </span><span class="job-person">${escape(nameLabel)}</span>`;
    if (!target) return `<span class="${classes}">${content}</span>`;
    const id = escape(target).replaceAll('"', '&quot;');
    const hint = `Open Job and mention ${id}`;
    return `<button type="button" class="${classes} job-mention-chip" data-mention-target="${id}" data-mention-tooltip="${hint}" aria-description="${hint}">${content}</button>`;
}

export function jobAssignmentChips(job, presentation, normalizeRecipient) {
    if (job.status === 'archived' || presentation.filter === 'done') return '';
    const escape = window.escapeHtml;
    const chip = (label, detail, kind, busy = false) => {
        const title = escape(detail).replaceAll('"', '&quot;');
        const dot = busy ? '<span class="job-assignment-dot" aria-hidden="true"></span>' : '';
        return `<span class="job-assignment job-assignment-${kind}" data-hint="${title}">${dot}${escape(label)}</span>`;
    };
    const waiting = () => chip('Waiting for worker', 'No worker assigned', 'waiting');
    if (!presentation.workflow) {
        const assignee = window.agentConfig?.[job.assignee]?.label || job.assignee;
        return assignee ? jobMentionChip('Assigned', assignee, 'job-assignment job-assignment-manual', job.assignee, normalizeRecipient) : waiting();
    }

    const assignments = presentation.assignments;
    if (!assignments) return '';
    if (!assignments.length) return waiting();
    const describe = ({ name, role, task, state }) => [
        name, jobAssignmentRoles.get(role), task, state === 'busy' ? 'In progress' : 'Assigned',
    ].filter(Boolean).join(' · ');
    const visible = assignments.slice(0, 2).map(assignment => {
        const { name, role, state } = assignment;
        const review = role === 'review' || role === 'spec-review';
        const label = review ? `${jobAssignmentRoles.get(role)}: ${name}` : name;
        return chip(label, describe(assignment), review ? 'review' : 'worker', state === 'busy');
    });
    const extra = assignments.slice(2);
    if (extra.length) visible.push(chip(`+${extra.length}`, extra.map(describe).join('\n'), 'more'));
    return visible.join('');
}

export function jobWaitingOnChip(job, normalizeRecipient, jobs = []) {
    if (!jobIsActive(job)) return '';
    if (job.wait_target) return typedWaitBadge(job.wait_target, jobs);
    if (!job.waiting_on) return '';
    const human = job.waiting_on === 'Derek';
    const name = human ? 'Derek' : window.agentConfig?.[job.waiting_on]?.label || job.waiting_on;
    const classes = 'job-assignment job-waiting-on';
    if (human) return `<span class="${classes} job-waiting-on-human"><span class="job-role">Waiting on: </span><span class="job-person">Derek</span></span>`;
    return jobMentionChip('Waiting on', name, `${classes} job-waiting-on-agent`, job.waiting_on, normalizeRecipient);
}

export function jobWatchdogBadge(job) {
    return job.watchdog?.stalled === true ? '<span class="job-stalled-badge">Stalled</span>' : '';
}
