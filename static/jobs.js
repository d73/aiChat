/**
 * jobs.js -- Jobs panel UI module
 *
 * Extracted from chat.js (PR 3 of monolith breakup).
 * Depends on core.js (Hub) and store.js (Store) loaded first.
 *
 * Owns all job state, rendering, and interaction logic.
 * Subscribes to Hub for WS events.
 *
 * Reads from window: activeChannel, username, SESSION_TOKEN, ws,
 *                    agentConfig, escapeHtml, getColor, renderMarkdown,
 *                    getMentionCandidates, openImageModal,
 *                    _preserveScroll,
 *                    soundEnabled, playNotificationSound
 */

// ---------------------------------------------------------------------------
// Job state (moved from chat.js globals)
// ---------------------------------------------------------------------------

let jobsData = []; // all jobs from server
let activeJobId = null; // read by the classic attachment picker
let jobUnread = {}; // { job_id: unread_message_count }
let pendingDelete = null;

let jobReorderMute = null; // { ids:Set<number>, channel, status, until:number, suppressed:boolean }
let jobReorderMuteTimer = null;
const pendingWatchdogActions = new Set();
const dismissedWatchdogAlerts = new Set();
const jobLinkParam = new URLSearchParams(window.location.search).get('job');
const linkedJobId = /^\d+$/.test(jobLinkParam ?? '') ? Number(jobLinkParam) : null;
let openInitialJob = null;
let mainJob = null;

function isViewingJob(id) {
    return activeJobId === id && !document.getElementById('jobs-conversation-view').closest('.hidden, [hidden], [inert]');
}

const jobAttention = window.createJobAttention({
    getJobs: () => jobsData,
    isViewing: isViewingJob,
    onChange: refreshJobAttention,
    lookupDecision: async id => {
        const response = await fetch(`/api/messages/${id}`, {
            cache: 'no-store', headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (response.status === 404) return null;
        if (!response.ok) throw new Error(`Could not load decision #${id}`);
        return response.json();
    },
});
// The page loads this file as a classic script. Load the scoped board once
// while keeping the panel and plugin entry points available at startup.
let jobsBoard;
const jobsBoardReady = import('./jobs/board.js?v=10').then(({ createJobsBoard }) => {
    jobsBoard = createJobsBoard({
        getJobs: () => jobsData,
        getUnread: id => jobUnread[id],
        attentionReasons: jobAttention.reasons,
        jobFilter: () => jobFilters.size ? jobMatchesFilter : null,
        normalizeRecipient: _normalizeJobRecipient,
        openJobConversation,
        reorderJobWithinGroup,
        changeJobStatus: changeJobStatusFromBoard,
        deleteJobPermanent,
    });
    jobsBoard.initialize();
    return jobsBoard;
}).catch(error => console.error('Failed to load the Jobs board:', error));

function withJobsBoard(action) {
    if (jobsBoard) action(jobsBoard);
    else jobsBoardReady.then(board => { if (board) action(board); });
}

function renderJobsList() {
    withJobsBoard(board => board.render());
}

function registerJobPresentation(id, stages) {
    if (jobsBoard) return jobsBoard.registerPresentation(id, stages);
    const ready = jobsBoardReady.then(board => board?.registerPresentation(id, stages));
    return (rows, status) => {
        ready.then(update => update?.(rows, status));
    };
}

// Keep the classic entry points for inline handlers, attachments and chat.js.
// Board rendering and WebSocket record updates can run while the detail loads.
let jobDetail;
const jobDetailReady = import('./jobs/detail.js?v=18').then(({ createJobDetail }) => {
    jobDetail = createJobDetail({
        getJob: id => jobsData.find(job => job.id === id),
        onActiveJobChange: id => {
            activeJobId = id;
            if (mainJob && id) {
                setMainJobDestination(id);
            }
            refreshSidebarJobs();
        },
        markJobRead,
        renderJobsList,
        restoreBoardFocus: jobId => withJobsBoard(board => {
            board.render();
            board.focusJob(jobId);
        }),
        getJobRecipientOptions,
        normalizeRecipient: _normalizeJobRecipient,
        uploadAttachment,
        createAttachmentPreview,
        attachmentMarkup,
        updateJobWatchdogHeader,
        postJobAction,
        getJobs: () => jobsData,
        applyJobUpdate: (previous, updated) => {
            const current = jobsData.find(job => job.id === previous.id);
            if (current === previous && updated?.id === previous.id) handleJobEvent('update', updated);
        },
    });
    return jobDetail;
}).catch(error => console.error('Failed to load Job detail:', error));

function withJobDetail(action) {
    if (jobDetail) return action(jobDetail);
    return jobDetailReady.then(detail => detail && action(detail));
}

function updateJobReplyTargetUI() {
    jobDetail?.updateJobReplyTargetUI();
}

function openJobConversation(jobId, mentionTarget, options) {
    return withJobDetail(detail => detail.openJobConversation(jobId, mentionTarget, options));
}

// ---------------------------------------------------------------------------
// Message Renderers
// ---------------------------------------------------------------------------
// Register job message renderers so appendMessage in chat.js can
// delegate to us via window._messageRenderers[msg.type](el, msg).

if (!window._messageRenderers) window._messageRenderers = {};

window._messageRenderers['job_created'] = function (el, msg) {
    el.classList.add('system-msg', 'job-breadcrumb');
    const actId = msg.metadata?.job_id;
    if (actId && !jobsData.some(a => a.id === actId)) {
        el.style.display = 'none';
        el.dataset.hiddenReason = 'no-job-data';
    }
    if (actId) {
        el.innerHTML = `<span class="job-breadcrumb-link" onclick="openJobFromBreadcrumb(${actId})">
            <svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" style="vertical-align:-2px;margin-right:4px;opacity:0.6"><rect x="2" y="1" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/><rect x="9" y="8" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
            New job: <em>${window.escapeHtml(msg.text.replace('Job created: ', ''))}</em></span>`;
    } else {
        el.innerHTML = `<span class="msg-text">${window.escapeHtml(msg.text)}</span>`;
    }
};

// ---------------------------------------------------------------------------
// Job breadcrumb helpers
// ---------------------------------------------------------------------------

function _unhideResolvedBreadcrumbs() {
    // After jobsData is populated (e.g. from WS 'jobs' event), unhide any
    // breadcrumbs that were hidden during history replay because jobsData
    // was still empty when the job_created message was rendered.
    // Only targets elements with data-hidden-reason="no-job-data" to avoid
    // unhiding off-channel breadcrumbs hidden by the channel filter.
    const validIds = new Set(jobsData.map(a => a.id));
    document.querySelectorAll('.job-breadcrumb[data-hidden-reason="no-job-data"]').forEach(el => {
        const link = el.querySelector('.job-breadcrumb-link');
        if (!link) return;
        const onclick = link.getAttribute('onclick') || '';
        const m = onclick.match(/openJobFromBreadcrumb\((\d+)\)/);
        if (m && validIds.has(Number(m[1]))) {
            el.style.display = '';
            delete el.dataset.hiddenReason;
        }
    });
}

function _collapseJobBreadcrumbs(container, newEl) {
    // Collect consecutive job-breadcrumb elements ending with newEl
    const crumbs = [newEl];
    let prev = newEl.previousElementSibling;
    let existingGroup = null;
    while (prev) {
        if (prev.classList.contains('job-breadcrumb')) {
            crumbs.unshift(prev);
            prev = prev.previousElementSibling;
        } else if (prev.classList.contains('job-group')) {
            // Already a collapsed group — absorb its children
            existingGroup = prev;
            const inner = [...prev.querySelectorAll('.job-breadcrumb')];
            inner.forEach(c => crumbs.unshift(c));
            prev = prev.previousElementSibling;
            existingGroup.remove();
            break;
        } else {
            break;
        }
    }

    if (crumbs.length < 2) return; // nothing to collapse

    // Remember insertion point (the element after the last crumb = newEl)
    const insertBefore = newEl.nextSibling;

    // Build the group wrapper
    const group = document.createElement('div');
    group.className = 'job-group';
    const summary = document.createElement('div');
    summary.className = 'job-group-summary';
    summary.innerHTML = `<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" style="vertical-align:-2px;margin-right:4px;opacity:0.6"><rect x="2" y="1" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/><rect x="9" y="8" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>${crumbs.length} jobs were started`;
    summary.onclick = () => {
        group.classList.toggle('expanded');
    };
    group.appendChild(summary);

    const list = document.createElement('div');
    list.className = 'job-group-list';
    for (const c of crumbs) {
        list.appendChild(c); // moves from container into list
    }
    group.appendChild(list);

    // Insert group at the position where the crumbs were
    container.insertBefore(group, insertBefore);
}

function _repairJobGroup(group) {
    if (!group || !group.classList.contains('job-group')) return;
    const listEl = group.querySelector('.job-group-list');
    const remaining = listEl ? listEl.querySelectorAll('.job-breadcrumb') : [];
    if (remaining.length === 0) {
        group.remove();
    } else if (remaining.length === 1) {
        // Unwrap single breadcrumb out of the group
        group.replaceWith(remaining[0]);
    } else {
        // Update the count text
        const summary = group.querySelector('.job-group-summary');
        if (summary) {
            summary.innerHTML = summary.innerHTML.replace(/\d+ jobs were started/, `${remaining.length} jobs were started`);
        }
    }
}

// ---------------------------------------------------------------------------
// Jobs input setup
// ---------------------------------------------------------------------------

function getJobRecipientOptions() {
    const opts = [];
    for (const [name, cfg] of window.orderedAgentEntries()) {
        if (cfg.state === 'pending') continue;
        opts.push({
            name,
            label: cfg.label || name,
            // Match the agent pills, which honour the user's colour overrides.
            color: window.agentColorOverride?.(name) || cfg.color || 'var(--accent)',
        });
    }
    return opts;
}

function _normalizeJobRecipient(name, options = null) {
    if (!name) return '';
    const opts = options || getJobRecipientOptions();
    const wanted = String(name).toLowerCase();
    const hit = opts.find(o => o.name.toLowerCase() === wanted);
    return hit ? hit.name : '';
}

// ---------------------------------------------------------------------------
// Jobs panel toggle
// ---------------------------------------------------------------------------

// Store keys only. Needs You membership and counts are always computed live.
const jobFilters = new Set();
const jobFilterPanel = document.getElementById('jobs-view-filter');
const jobFilterButtons = document.querySelectorAll('.job-filter-trigger');
let jobFilterTrigger;

function jobMatchesFilter(job) {
    return !jobFilters.size || jobFilters.has(job.status)
        || (jobFilters.has('attention') && jobAttention.reasons(job.id).length > 0);
}

function refreshJobFilter() {
    document.getElementById('job-filter-count').textContent = '(' + jobAttention.attentionJobs().length + ')';
    const selected = [];
    for (const box of jobFilterPanel.querySelectorAll('input')) {
        box.checked = box.value === 'all' ? !jobFilters.size : jobFilters.has(box.value);
        if (box.checked) selected.push(box.parentElement.textContent.trim());
    }
    for (const button of jobFilterButtons) {
        const sidebar = button.classList.contains('sidebar-icon');
        const names = sidebar ? selected.map(name => name.replace(/ \(\d+\)$/, '')) : selected;
        const label = 'Filter Jobs: ' + names.join(', ');
        button.setAttribute('aria-label', label);
        if (sidebar) {
            button.toggleAttribute('data-filtered', jobFilters.size > 0);
            button.dataset.hint = label;
        } else {
            button.textContent = 'Filter: ' + (selected.length > 1 ? selected.length + ' filters' : selected[0]);
        }
    }
}

const filterKeys = ['open', 'done', 'archived', 'attention'];

function applyJobFilters(values) {
    const valid = Array.isArray(values) && values.length <= filterKeys.length
        && values.every(key => filterKeys.includes(key));
    const next = new Set(valid ? values : []);
    if (next.size === jobFilters.size && [...next].every(key => jobFilters.has(key))) return;
    jobFilters.clear();
    for (const key of next) jobFilters.add(key);
    refreshJobFilter();
    refreshSidebarJobs();
    renderJobsList();
}

jobFilterPanel.onchange = event => {
    const box = event.target;
    if (box.value === 'all') jobFilters.clear();
    else if (box.checked) jobFilters.add(box.value);
    else jobFilters.delete(box.value);
    // An explicit [] resets All, while old clients omit the key entirely.
    const keys = filterKeys.filter(key => jobFilters.has(key));
    try {
        localStorage.setItem(UI_PREF_STORAGE.job_filters, JSON.stringify(keys));
        saveUiPrefs();
    } catch (error) {
        window.showActionError('Could not save Job filters. This selection is temporary.', error);
    }
    refreshJobFilter();
    refreshSidebarJobs();
    renderJobsList();
};

function closeJobFilter(restoreFocus) {
    jobFilterPanel.hidePopover();
    if (restoreFocus) jobFilterTrigger?.focus({ preventScroll: true });
}

jobFilterPanel.addEventListener('toggle', () => {
    if (!jobFilterPanel.matches(':popover-open')) jobFilterTrigger?.setAttribute('aria-expanded', 'false');
});
jobFilterPanel.onkeydown = event => {
    if (event.key === 'Escape') {
        event.stopPropagation();
        event.preventDefault();
        closeJobFilter(true);
    }
};
for (const button of jobFilterButtons) {
    button.onclick = event => {
        event.preventDefault();
        if (jobFilterPanel.matches(':popover-open')) return closeJobFilter(true);
        jobFilterTrigger?.setAttribute('aria-expanded', 'false');
        jobFilterTrigger = button;
        button.setAttribute('aria-expanded', 'true');
        jobFilterPanel.showPopover({ source: button });
        const rect = button.getBoundingClientRect();
        const x = Math.min(rect.left, innerWidth - jobFilterPanel.offsetWidth - 8);
        const y = Math.min(rect.bottom + 4, innerHeight - jobFilterPanel.offsetHeight - 8);
        jobFilterPanel.style.left = Math.max(8, x) + 'px';
        jobFilterPanel.style.top = Math.max(8, y) + 'px';
        jobFilterPanel.querySelector('input:checked').focus({ preventScroll: true });
    };
}
refreshJobFilter();

function setMainJobDestination(id) {
    mainJob.id = id;
    document.getElementById('job-destination').textContent = 'Replying to Job #' + id;
}

// Keep the Job input, recipient picker and upload state together in the shared footer.
function openSidebarJob(id) {
    if (!jobsData.some(job => job.id === id)) return;
    let movedCurrentJob = false;
    if (!mainJob) {
        const timeline = document.getElementById('timeline');
        const host = document.getElementById('main-job-view');
        const conversation = document.getElementById('jobs-conversation-view');
        const viewport = document.getElementById('jobs-conv-messages');
        const sideJobId = activeJobId !== null && isViewingJob(activeJobId) ? activeJobId : null;
        const conversationScroll = viewport.scrollTop;
        movedCurrentJob = sideJobId === id;
        mainJob = { scroll: timeline.scrollTop, sideJobId };
        document.getElementById('input').before(conversation.querySelector('.jobs-conv-input'));
        host.append(conversation);
        host.hidden = host.inert = false;
        timeline.inert = true;
        document.body.classList.add('main-job');
        document.getElementById('main-job-return').textContent = '#' + (window.activeChannel || 'general');
        document.getElementById('jobs-list-view').classList.remove('hidden');
        viewport.scrollTop = conversationScroll;
        if (_isJobsListVisible() && sideJobId !== null) renderJobsList();
    }
    if (mainJob.id === id && isViewingJob(id)) return;
    setMainJobDestination(id);
    const requested = mainJob;
    return withJobDetail(detail => {
        if (requested !== mainJob || requested.id !== id) return;
        if (movedCurrentJob) {
            document.getElementById('jobs-conv-input-text').placeholder = 'Message Job #' + id + '…';
            refreshJobAttention([], { render: false });
            document.querySelector('#main-job-view .jobs-back-btn').focus({ preventScroll: true });
            return;
        }
        return detail.openJobConversation(id);
    });
}

function closeMainJob() {
    if (!mainJob) return false;
    const { id, scroll, sideJobId } = mainJob;
    const host = document.getElementById('main-job-view');
    const panel = document.getElementById('jobs-panel');
    const timeline = document.getElementById('timeline');
    jobDetail?.showJobsListView();
    const conversation = document.getElementById('jobs-conversation-view');
    conversation.append(document.querySelector('#input-row .jobs-conv-input'));
    document.getElementById('job-destination').textContent = '';
    panel.append(conversation);
    host.hidden = host.inert = true;
    mainJob = null;
    document.body.classList.remove('main-job');
    document.getElementById('main-job-return').textContent = '';
    timeline.inert = false;
    timeline.scrollTop = scroll;
    refreshJobAttention([], { render: false });
    if (sideJobId !== null && !panel.inert) openJobConversation(sideJobId, '', { focus: false });
    const entry = document.querySelector('.sidebar-job-open[data-job-id="' + id + '"]');
    (entry || document.getElementById('input')).focus({ preventScroll: true });
    return true;
}

document.getElementById('sidebar-show-jobs').onclick = () => {
    window._preserveScroll(() => window.setSidePanelOpen('jobs', true, { remember: true }));
    if (!mainJob) jobDetail?.showJobsListView();
    renderJobsList();
    document.querySelector('#jobs-list-view .job-filter-trigger').focus({ preventScroll: true });
};

new MutationObserver(refreshSidebarJobs).observe(document.getElementById('jobs-panel'), {
    attributes: true, attributeFilter: ['class'],
});
let sidebarRefreshPending = false;
function refreshSidebarJobs() {
    if (sidebarRefreshPending) return;
    sidebarRefreshPending = true;
    queueMicrotask(() => {
        sidebarRefreshPending = false;
        refreshJobFilter();
        window.renderSidebarJobs?.();
    });
}

function toggleJobsPanel(options) {
    window.toggleSidePanel('jobs', () => {
        if (!mainJob) jobDetail?.showJobsListView();
        const targets = jobAttention.attentionJobs();
        if (targets.length) withJobsBoard(board => board.revealAttention(targets));
        else renderJobsList();
    }, options);
}

const dismissedJobAttention = new Set();

function refreshJobAttention(newRequests = [], { render = true } = {}) {
    for (const id of newRequests) dismissedJobAttention.delete(id);
    refreshSidebarJobs();
    const ids = jobAttention.attentionJobs();
    for (const id of dismissedJobAttention) if (!ids.includes(id)) dismissedJobAttention.delete(id);
    const toggle = document.getElementById('jobs-toggle');
    const back = document.querySelector('.jobs-back-btn');
    const notice = document.getElementById('jobs-attention-notice');
    const label = ids.map(id => `#${id}`).join(', ');
    for (const [button, base, tooltip] of [[toggle, 'Jobs', 'Jobs'], [back, 'Back to Jobs', 'Back to Jobs (Esc)']]) {
        if (!button) continue;
        if (button === back && mainJob) {
            const channel = document.getElementById('main-job-return').textContent;
            back.setAttribute('aria-label', 'Back to ' + channel);
            back.dataset.hint = 'Back to ' + channel + ' (Esc)';
            back.classList.remove('needs-you');
            back.removeAttribute('aria-description');
            continue;
        }
        const text = ids.length ? `${base} — ${label} needs your input` : base;
        button.classList.toggle('needs-you', ids.length > 0);
        button.dataset.hint = button === back || !ids.length ? tooltip : text;
        button.setAttribute('aria-label', button === back ? base : text);
        if (button === back && ids.length) button.setAttribute('aria-description', `${label} needs your input`);
        else button.removeAttribute('aria-description');
    }

    if (notice) {
        const id = ids.find(id => !dismissedJobAttention.has(id));
        const text = activeJobId != null && id != null ? `#${id} needs your input · ${jobAttention.reasons(id).join(', ')}` : '';
        const hadFocus = notice.contains(document.activeElement);
        notice.hidden = !text;
        if (notice.dataset.jobId !== String(id) || notice.firstElementChild.textContent !== text) {
            notice.dataset.jobId = String(id);
            const [message, jump, dismiss] = notice.children;
            message.textContent = text;
            jump.textContent = `Jump to #${id}`;
            jump.onclick = () => openJobConversation(id);
            dismiss.onclick = () => {
                dismissedJobAttention.add(id);
                refreshJobAttention([], { render: false });
                back?.focus({ preventScroll: true });
            };
            if (!text && hadFocus) back?.focus({ preventScroll: true });
        }
    }

    const targets = newRequests.filter(id => ids.includes(id));
    const panel = document.getElementById('jobs-panel');
    const opening = !mainJob && targets.length > 0 && panel?.classList.contains('hidden');
    if (opening) {
        const focused = document.activeElement;
        const replaced = focused?.closest('#rules-panel, #schedules-panel, #settings-bar, #pins-panel');
        window._preserveScroll(() => {
            window.setSidePanelOpen('jobs', true);
            jobDetail?.showJobsListView();
            if (replaced?.classList.contains('hidden')) {
                document.getElementById('jobs-list')?.focus({ preventScroll: true });
            }
        });
    }
    if (_isJobsListVisible()) {
        if (targets.length) withJobsBoard(board => board.revealAttention(targets));
        else if (render) renderJobsList();
    }
    if (targets.length) {
        const status = document.getElementById('job-attention-status');
        if (status) status.textContent = targets.map(id =>
            `Job #${id} needs your input: ${jobAttention.reasons(id).join(', ')}.`
        ).join(' ') + (opening ? ' Jobs panel opened.' : '');
    }
}

Hub.on('attention_preference', () => refreshJobAttention());
Hub.on('message_update', event => jobAttention.noteDecision(event.message));
Hub.on('delete', event => jobAttention.removeDecisions(event.ids || []));

// ---------------------------------------------------------------------------
// Job sorting and ordering helpers
// ---------------------------------------------------------------------------

function _applyLocalJobOrder(status, orderedIds) {
    const n = orderedIds.length;
    const byId = new Map();
    orderedIds.forEach((id, idx) => byId.set(Number(id), n - idx));
    for (const a of jobsData) {
        if (a.status !== status) continue;
        const nextOrder = byId.get(Number(a.id));
        if (nextOrder != null) a.sort_order = nextOrder;
    }
}

function _isJobsListVisible() {
    return !document.getElementById('jobs-list-view').closest('.hidden, [inert]');
}

function _beginJobReorderMute({ ids = [], channel = window.activeChannel, status = null, durationMs = 650 } = {}) {
    const muteIds = new Set(
        (ids || []).map(id => Number(id)).filter(id => Number.isFinite(id))
    );
    if (muteIds.size === 0) return;
    const ttl = Math.max(180, Number(durationMs) || 0);
    if (jobReorderMuteTimer) clearTimeout(jobReorderMuteTimer);
    jobReorderMute = {
        ids: muteIds,
        channel,
        status,
        until: Date.now() + ttl,
        suppressed: false,
    };
    jobReorderMuteTimer = setTimeout(() => {
        const muted = jobReorderMute;
        jobReorderMute = null;
        jobReorderMuteTimer = null;
        if (muted && muted.suppressed && _isJobsListVisible()) {
            renderJobsList();
        }
    }, ttl);
}

function _shouldSuppressJobUpdateRender(data) {
    if (!jobReorderMute || !data) return false;
    if (Date.now() > jobReorderMute.until) {
        if (jobReorderMuteTimer) {
            clearTimeout(jobReorderMuteTimer);
            jobReorderMuteTimer = null;
        }
        jobReorderMute = null;
        return false;
    }
    const id = Number(data.id);
    if (!Number.isFinite(id) || !jobReorderMute.ids.has(id)) return false;
    if (jobReorderMute.status && data.status !== jobReorderMute.status) return false;
    jobReorderMute.suppressed = true;
    return true;
}

async function _persistJobOrder(status, orderedIds) {
    const resp = await fetch('/api/jobs/reorder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
        body: JSON.stringify({ status, ordered_ids: orderedIds }),
    });
    if (!resp.ok) {
        throw new Error(`Failed to persist order: ${resp.status}`);
    }
}

async function reorderJobWithinGroup(status, draggedId, targetId, insertAfter) {
    const board = jobsBoard ?? await jobsBoardReady;
    if (!board) return;
    const ordered = board.orderedIds(status);
    const from = ordered.indexOf(Number(draggedId));
    const to = ordered.indexOf(Number(targetId));
    if (from < 0 || to < 0 || from === to) return;

    const [moved] = ordered.splice(from, 1);
    let insertAt = to + (insertAfter ? 1 : 0);
    if (from < insertAt) insertAt -= 1;
    ordered.splice(insertAt, 0, moved);

    _beginJobReorderMute({ ids: ordered, status });
    _applyLocalJobOrder(status, ordered);
    board.flipRender();
    try {
        await _persistJobOrder(status, ordered);
    } catch (err) {
        console.error(err);
        // Reload canonical state from server on failure.
        try {
            const resp = await fetch('/api/jobs', {
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (resp.ok) {
                jobsData = await resp.json();
                syncJobUnreadCache();
                renderJobsList();
            }
        } catch (reloadErr) {
            console.error('Failed to reload jobs after reorder failure:', reloadErr);
        }
    }
}

async function changeJobStatusFromBoard(jobId, status) {
    try {
        const response = await fetch(`/api/jobs/${jobId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ status }),
        });
        if (!response.ok) throw new Error(`Status change rejected: ${response.status}`);
        const job = jobsData.find(job => String(job.id) === String(jobId));
        _beginJobReorderMute({ ids: [jobId], channel: window.activeChannel, status });
        if (job) job.status = status;
        jobsBoard.flipRender();
    } catch (err) {
        console.error('Failed to change status:', err);
    }
}

// ---------------------------------------------------------------------------
// Job WS event handler
// ---------------------------------------------------------------------------

function handleJobEvent(action, data) {
    let suppressListRender = false;
    if (action === 'create') {
        if (!jobsData.some(a => a.id === data.id)) jobsData.push(data);
        if (!Object.prototype.hasOwnProperty.call(jobUnread, data.id)) {
            jobUnread[data.id] = 0;
        }
    } else if (action === 'update') {
        const idx = jobsData.findIndex(a => a.id === data.id);
        if (idx >= 0) jobsData[idx] = data;
        jobDetail?.updateJobRecord(data);
        if (!Object.prototype.hasOwnProperty.call(jobUnread, data.id)) {
            jobUnread[data.id] = 0;
        }
        suppressListRender = _shouldSuppressJobUpdateRender(data);
    } else if (action === 'message') {
        // data = { job_id, message }
        const job = jobsData.find(a => a.id === data.job_id);
        const sender = data.message.sender ? String(data.message.sender) : '';
        const isSelfMessage = sender.toLowerCase() === window.username.toLowerCase();
        if (!jobAttention.noteMessage(data.job_id, data.message, isSelfMessage)) return;
        if (job) {
            if (!job.messages) job.messages = [];
            if (!job.messages.some(message => message.id === data.message.id)) job.messages.push(data.message);
        }
        const msgType = data.message.type || 'chat';
        const isViewingThis = jobDetail?.receiveJobMessage(data, sender, isSelfMessage);

        // Play notification sound for new job messages from others (matching channel behavior)
        if (window.soundEnabled && !document.hasFocus() && msgType === 'chat' && !isSelfMessage && sender && window.mentionsUser && window.mentionsUser(data.message.text)) {
            window.playNotificationSound(sender);
        }

        // If we're viewing this job, append the message. Otherwise count unread.
        if (isViewingThis) {
            jobDetail.appendLiveMessage(data.message);
            markJobRead(data.job_id);
        } else if (!isSelfMessage) {
            jobUnread[data.job_id] = (jobUnread[data.job_id] || 0) + 1;
            // A mention of you in another job thread plays the normal mention sound
            if (window.soundEnabled && document.hasFocus() && msgType === 'chat' && window.playNotificationSound && window.mentionsUser && window.mentionsUser(data.message.text)) {
                window.playNotificationSound(sender);
            }
        }
    } else if (action === 'message_delete') {
        // data = { job_id, message_id }
        jobDetail?.queueThreadUpdate(data.job_id, data.message_id, null);
        const job = jobsData.find(a => a.id === data.job_id);
        if (job && Array.isArray(job.messages)) {
            const hit = job.messages.find(m => Number(m.id) === Number(data.message_id));
            if (hit) {
                hit.deleted = true;
                hit.text = '';
                hit.attachments = [];
            }
        }
        jobDetail?.removeLiveMessage(data.job_id, data.message_id);
        jobAttention.removeMention(data.job_id, data.message_id);
    } else if (action === 'delete') {
        jobsData = jobsData.filter(a => a.id !== data.id);
        delete jobUnread[data.id];
        // Remove breadcrumb from timeline and fix stale group wrappers
        document.querySelectorAll('.job-breadcrumb').forEach(el => {
            const link = el.querySelector('.job-breadcrumb-link');
            if (link) {
                const onclick = link.getAttribute('onclick') || '';
                if (onclick.includes(`openJobFromBreadcrumb(${data.id})`)) {
                    const group = el.closest('.job-group');
                    el.remove();
                    if (group) _repairJobGroup(group);
                }
            }
        });
        jobDetail?.forgetDeletedJob(data.id);
    }
    if (['create', 'update', 'delete'].includes(action)) jobDetail?.renderHeader();
    updateJobsBadge();
    const requests = jobAttention.sync(true);
    refreshJobAttention(requests, { render: false });
    if (requests.length && _isJobsListVisible()) return;
    // Re-render list if visible
    if (_isJobsListVisible()) {
        if (suppressListRender) return;
        renderJobsList();
    }
}

// ---------------------------------------------------------------------------
async function postJobAction(path, body) {
    const response = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
        body: JSON.stringify(body),
    });
    await window.requireOk(response);
    return response.json();
}

let managedAgentStatus = {};
Hub.on('status', event => {
    managedAgentStatus = event.data || {};
    const active = jobsData.find(job => job.id === activeJobId);
    if (active) updateQuotaJobCard(active, false);
});

function updateQuotaJobCard(job, reset) {
    const card = document.getElementById('job-quota-card');
    if (!card) return;
    const pause = job.quota_pause_card;
    const fallback = job.quota_fallback;
    const runtime = managedAgentStatus[job.assignee]?.managed_status;
    const held = ['Rate-Limited', 'Sign-in required', 'Check prior work'].includes(runtime);
    card.hidden = !pause && !fallback && !held;
    if (card.hidden) return;
    const title = card.querySelector('#job-quota-title');
    const detail = card.querySelector('#job-quota-detail');
    const deadline = card.querySelector('#job-quota-deadline');
    const actions = card.querySelector('#job-quota-actions');
    const fallbackNote = card.querySelector('#job-quota-fallback');
    const feedback = card.querySelector('#job-quota-feedback');
    if (reset || card.dataset.episode !== (pause?.episode || '')) feedback.textContent = '';
    card.dataset.episode = pause?.episode || '';
    title.textContent = pause?.state === 'transferred' ? `Quota handoff completed on Job #${job.id}`
        : pause ? `${job.assignee} is quota-paused on Job #${job.id}` : 'Assigning leader is quota-paused';
    const minutes = Math.max(0, Math.ceil((pause?.deadline - Date.now() / 1000) / 60));
    deadline.textContent = pause?.state === 'waiting' && pause.deadline
        ? (minutes ? `Auto-handoff in ${minutes}m` : 'Auto-handoff due') : '';
    const reason = { quota: 'Usage limit reached', spend_limit: 'Monthly spend limit reached',
        both: 'Usage and monthly spend limits reached' }[pause?.reason];
    const retry = pause?.retry_at ? new Date(pause.retry_at).toLocaleTimeString([], {
        hour: 'numeric', minute: '2-digit',
    }) : '';
    detail.textContent = pause?.state === 'transferred' ? 'Ownership and checkpoint transferred.'
        : [reason, retry && `provider retry ~${retry}`, pause?.detail, pause?.state === 'offered' && 'Handoff offered',
            pause && 'Ownership and checkpoint are preserved'].filter(Boolean).join(' · ');
    actions.hidden = !pause || pause.state === 'transferred' || !window.quotaHandoffEditable;
    fallbackNote.hidden = !fallback;
    fallbackNote.textContent = fallback?.name
        ? `Temporary assigning-leader fallback active (${fallback.name}) for Waiting on, reassignment and closure.`
        : fallback ? 'No eligible assigning-leader fallback is available.' : '';
    if (!pause && held) {
        title.textContent = job.assignee + ' · ' + runtime + ' · Job #' + job.id;
        detail.textContent = 'Automatic work paused. Ownership is preserved. '
            + (runtime === 'Sign-in required' ? 'Sign in locally, then check' : 'Check')
            + ' the managed pane before resuming or ask the assigning leader to reassign.';
    }
    for (const button of actions.querySelectorAll('button')) {
        button.onclick = async () => {
            const episode = pause.episode;
            button.disabled = true;
            try {
                const updated = await postJobAction(`/api/jobs/${job.id}/quota-handoff`, {
                    episode, choice: button.dataset.quotaChoice,
                });
                if (activeJobId === job.id && card.dataset.episode === episode) {
                    updateQuotaJobCard(updated, false);
                    feedback.textContent = button.dataset.quotaChoice === 'wait' ? 'Keeping current handoff policy.'
                        : updated.quota_pause_card?.detail || 'Handoff offered.';
                }
            } catch (error) {
                if (activeJobId === job.id && card.dataset.episode === episode) {
                    feedback.textContent = error.message || 'Could not update quota handoff.';
                }
            } finally {
                button.disabled = false;
            }
        };
    }
}

function updateJobWatchdogHeader(job, reset = false) {
    updateQuotaJobCard(job, reset);
    const badge = document.getElementById('job-stalled-indicator');
    const button = document.getElementById('job-watchdog-snooze');
    const controls = document.getElementById('job-watchdog-controls');
    badge.hidden = job.watchdog?.stalled !== true;
    button.hidden = !window.SESSION_TOKEN || !job.watchdog || job.status !== 'done';
    const until = job.watchdog?.snoozed_until;
    button.dataset.hint = until > Date.now() / 1000
        ? 'Snooze watchdog (snoozed until ' + new Date(until * 1000).toLocaleString() + ')'
        : 'Snooze watchdog';
    button.setAttribute('aria-label', button.dataset.hint);
    controls.hidden = button.hidden;
    if (reset || button.hidden) {
        controls.querySelector('[role="status"]').textContent = '';
        setWatchdogDurations(button, controls.querySelector('.job-watchdog-durations'), false);
    }
}

function setWatchdogDurations(toggle, durations, open) {
    durations.hidden = !open;
    toggle.setAttribute('aria-expanded', String(open));
}

function bindWatchdogSnooze(toggle, controls, getTarget) {
    const durations = controls.querySelector('.job-watchdog-durations');
    toggle.addEventListener('click', () => {
        setWatchdogDurations(toggle, durations, durations.hidden);
        if (!durations.hidden) durations.querySelector('button').focus();
    });
    durations.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;
        event.stopPropagation();
        setWatchdogDurations(toggle, durations, false);
        toggle.focus();
    });
    for (const button of durations.querySelectorAll('button')) {
        button.addEventListener('click', async () => {
            const target = getTarget();
            const action = { action: 'snooze', minutes: Number(button.dataset.minutes) };
            const saved = await runWatchdogAction(target, action, controls);
            if (getTarget()?.uid !== target?.uid) return;
            if (!controls.isConnected || controls.hidden) return;
            if (saved) {
                setWatchdogDurations(toggle, durations, false);
                toggle.focus();
            } else {
                button.focus();
            }
        });
    }
}

async function runWatchdogAction(target, body, controls) {
    const feedback = controls.querySelector('[role="status"]');
    const current = jobsData.find(job => job.id === target?.id);
    if (!current || current.uid !== target.uid || current.status !== 'done' || !current.watchdog) {
        feedback.textContent = 'The watchdog is unavailable for this Job.';
        return false;
    }
    if (pendingWatchdogActions.has(current.uid)) {
        feedback.textContent = 'A watchdog action is already pending for this Job.';
        return false;
    }
    const priorWatchdog = current.watchdog;
    const buttons = controls.querySelectorAll('button');
    const report = message => {
        if (controls.id !== 'job-watchdog-controls' || activeJobId === current.id) feedback.textContent = message;
    };
    pendingWatchdogActions.add(current.uid);
    buttons.forEach(button => { button.disabled = true; });
    feedback.textContent = body.action === 'snooze' ? 'Snoozing watchdog…' : 'Re-pinging agent…';
    try {
        const updated = await postJobAction(`/api/jobs/${current.id}/watchdog/actions`, body);
        const latest = jobsData.find(job => job.id === current.id);
        // A newer snapshot or event always takes precedence over the action response.
        if (latest?.uid === current.uid && latest.watchdog === priorWatchdog && updated.uid === current.uid) {
            latest.watchdog = updated.watchdog;
            if (activeJobId === latest.id) updateJobWatchdogHeader(latest);
            if (_isJobsListVisible()) renderJobsList();
        }
        report(body.action === 'snooze' ? 'Watchdog snoozed.' : 'Agent re-ping sent.');
        return true;
    } catch (error) {
        report(error.message);
        return false;
    } finally {
        pendingWatchdogActions.delete(current.uid);
        buttons.forEach(button => { button.disabled = false; });
    }
}

function appendJobWatchdogAlert(el, msg) {
    const alert = msg.metadata?.job_watchdog;
    if (!['leader', 'operator'].includes(alert?.stage) || !Number.isSafeInteger(alert.job_id) || alert.job_id < 1
        || typeof alert.job_uid !== 'string' || !alert.job_uid || alert.job_url !== `/?job=${alert.job_id}`
        || dismissedWatchdogAlerts.has(msg.id)) return;
    const target = { id: alert.job_id, uid: alert.job_uid };
    const controls = document.createElement('div');
    controls.className = 'job-watchdog-alert';
    controls.innerHTML = `
        <a class="job-watchdog-link" href="${alert.job_url}">Open Job #${target.id}</a>
        ${alert.stage === 'operator' && window.SESSION_TOKEN ? `<div class="job-watchdog-buttons" role="group" aria-label="Watchdog actions">
            <button class="decision-choice" type="button">Re-ping agent</button>
            <button class="decision-choice" type="button" aria-expanded="false">Snooze watchdog</button>
            <button class="decision-choice" type="button">Leave as-is</button>
        </div>` : ''}
        <div class="job-watchdog-feedback" role="status"></div>`;
    const link = controls.querySelector('a');
    link.addEventListener('click', event => {
        const job = jobsData.find(row => row.id === target.id);
        if (job && job.uid !== target.uid) {
            event.preventDefault();
            controls.querySelector('[role="status"]').textContent = 'This alert no longer matches the linked Job.';
        } else if (job && !(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) {
            event.preventDefault();
            void openJobFromBreadcrumb(job.id);
        }
    });
    const [reping, snooze, leave] = controls.querySelectorAll('.job-watchdog-buttons button');
    if (reping) {
        const durations = document.getElementById('job-watchdog-durations').cloneNode(true);
        durations.id = `watchdog-alert-durations-${msg.id}`;
        durations.hidden = true;
        durations.querySelectorAll('button').forEach(button => { button.disabled = false; });
        snooze.setAttribute('aria-controls', durations.id);
        controls.querySelector('[role="status"]').before(durations);
        bindWatchdogSnooze(snooze, controls, () => target);
        reping.addEventListener('click', async () => {
            await runWatchdogAction(target, { action: 'reping' }, controls);
            if (controls.isConnected) reping.focus();
        });
        leave.addEventListener('click', () => {
            dismissedWatchdogAlerts.add(msg.id);
            const destination = el.querySelector('.chat-bubble') || el;
            destination.tabIndex = -1;
            destination.focus({ preventScroll: true });
            controls.remove();
        });
    }
    if (el.classList.contains('system-msg')) el.classList.add('job-watchdog-system-message');
    const text = el.querySelector('.msg-text');
    if (text) text.after(controls);
    else el.append(controls);
}

// Delete-Job Lightbox
// ---------------------------------------------------------------------------

function showDeleteJobModal(jobId) {
    const job = jobsData.find(item => item.id === jobId);
    if (pendingDelete || !window.SESSION_TOKEN || job?.status !== 'archived') return;
    let modal = document.getElementById('delete-job-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'delete-job-modal';
        modal.className = 'delete-job-modal hidden';
        modal.innerHTML = `
            <div class="delete-job-dialog" role="alertdialog" aria-modal="true" aria-labelledby="delete-job-title" aria-describedby="delete-job-target">
                <h3 id="delete-job-title" class="delete-job-title">Delete Job Permanently?</h3>
                <p class="delete-job-subtitle">This removes the job and its messages permanently. This cannot be undone.</p>
                <div id="delete-job-target" class="delete-job-target"></div>
                <p class="delete-job-error" role="alert"></p>
                <div class="delete-job-actions">
                    <button class="delete-job-cancel">Cancel</button>
                    <button class="delete-job-confirm">Delete</button>
                </div>
            </div>`;
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeDeleteJobModal();
        });
        window.addEventListener('keydown', event => {
            if (!pendingDelete) return;
            if (event.key === 'Escape') {
                event.preventDefault();
                event.stopPropagation();
                closeDeleteJobModal();
            } else if (event.key === 'Tab') {
                event.preventDefault();
                const cancel = modal.querySelector('.delete-job-cancel');
                (document.activeElement === cancel ? modal.querySelector('.delete-job-confirm') : cancel).focus();
            }
        }, true);
        modal.querySelector('.delete-job-cancel').onclick = closeDeleteJobModal;
        modal.querySelector('.delete-job-confirm').onclick = confirmDeleteJobPermanent;
        document.body.appendChild(modal);
    }
    pendingDelete = { jobId, uid: job.uid, trigger: document.activeElement, busy: false };
    modal.querySelector('.delete-job-target').textContent = '#' + jobId + ' · ' + job.title;
    modal.querySelector('.delete-job-error').textContent = '';
    modal.classList.remove('hidden');
    modal.querySelector('.delete-job-cancel').focus();
}

function closeDeleteJobModal() {
    if (!pendingDelete || pendingDelete.busy) return;
    document.getElementById('delete-job-modal').classList.add('hidden');
    pendingDelete.trigger?.focus({ preventScroll: true });
    pendingDelete = null;
}

// Breadcrumb navigation
// ---------------------------------------------------------------------------

async function openJobFromBreadcrumb(jobId) {
    const job = jobsData.find(a => a.id === jobId);
    if (!job) return;
    window._preserveScroll(() => window.setSidePanelOpen('jobs', true, { remember: true }));
    await openJobConversation(jobId);
}

// ---------------------------------------------------------------------------
// Permanent delete for archived jobs
// ---------------------------------------------------------------------------

async function deleteJobPermanent(jobId) {
    showDeleteJobModal(jobId);
}

async function confirmDeleteJobPermanent() {
    const target = pendingDelete;
    if (!target || target.busy) return;
    const modal = document.getElementById('delete-job-modal');
    const error = modal.querySelector('.delete-job-error');
    const { jobId, uid } = target;
    const matches = item => item.id === jobId && item.uid === uid;
    if (!window.SESSION_TOKEN || jobsData.find(matches)?.status !== 'archived') {
        error.textContent = 'This Job is no longer available for deletion.';
        return;
    }
    target.busy = true;
    error.textContent = '';
    const confirm = modal.querySelector('.delete-job-confirm');
    confirm.disabled = true;
    try {
        const response = await fetch(`/api/jobs/${jobId}?permanent=true`, {
            method: 'DELETE',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!response.ok) throw new Error('Delete failed');
    } catch {
        error.textContent = 'Could not delete this Job. Please try again.';
        return;
    } finally {
        target.busy = false;
        confirm.disabled = false;
    }
    closeDeleteJobModal();
    const list = document.getElementById('jobs-list');
    const position = list.scrollTop;
    jobDetail?.forgetJobScroll(jobId);
    jobsData = jobsData.filter(item => !matches(item));
    renderJobsList();
    list.scrollTop = position;
    updateJobsBadge();
}

// Unread badge helpers
// ---------------------------------------------------------------------------

function syncJobUnreadCache() {
    const validIds = new Set((jobsData || []).map(a => Number(a.id)));
    for (const id of validIds) {
        if (!Object.prototype.hasOwnProperty.call(jobUnread, id)) {
            jobUnread[id] = 0;
        }
    }
    for (const key of Object.keys(jobUnread)) {
        const id = Number(key);
        if (!validIds.has(id)) {
            delete jobUnread[key];
        }
    }
}

function updateJobsBadge() {
    refreshSidebarJobs();
    const badge = document.getElementById('jobs-badge');
    if (!badge) return;
    let total = 0;
    for (const count of Object.values(jobUnread)) {
        total += Number(count || 0);
    }
    badge.textContent = total > 99 ? '99+' : String(total);
    badge.classList.toggle('hidden', total === 0);
}

function markJobRead(jobId) {
    if (jobId == null) return;
    jobUnread[jobId] = 0;
    updateJobsBadge();
    jobAttention.markRead(jobId);
    refreshJobAttention(jobAttention.sync(), { render: false });
}

// ---------------------------------------------------------------------------
// Hub subscriptions -- handle job WebSocket events
// ---------------------------------------------------------------------------

Hub.on('jobs', function (event) {
    jobsData = event.data || [];
    for (const job of jobsData) jobAttention.seedThread(job);
    refreshJobAttention(jobAttention.sync(false, { refreshDecisions: true }), { render: false });
    const extantIds = new Set(jobsData.map(job => job.id));
    jobDetail?.reconcileJobs(extantIds);
    syncJobUnreadCache();
    updateJobsBadge();
    renderJobsList();
    const active = jobsData.find(job => job.id === activeJobId);
    if (active) updateJobWatchdogHeader(active);
    jobDetail?.renderHeader();
    if (openInitialJob) {
        const open = openInitialJob;
        openInitialJob = null;
        void open(extantIds.has(linkedJobId));
    }
    // Unhide breadcrumbs that were hidden because jobsData was empty during replay
    _unhideResolvedBreadcrumbs();
});

Hub.on('job', function (event) {
    handleJobEvent(event.action, event.data);
});

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _jobsInit(restoreSidePanel, revealLinkedJobPanel) {
    withJobDetail(detail => detail.init());
    bindWatchdogSnooze(document.getElementById('job-watchdog-snooze'),
        document.getElementById('job-watchdog-controls'),
        () => jobsData.find(job => job.id === activeJobId));
    if (!Number.isSafeInteger(linkedJobId) || linkedJobId <= 0) {
        restoreSidePanel();
        return;
    }
    openInitialJob = async available => {
        try {
            if (available && await openJobConversation(linkedJobId, '', {
                focus: false, reveal: revealLinkedJobPanel,
            })) return;
        } catch (error) {
            console.error('Failed to open linked Job:', error);
        }
        restoreSidePanel();
    };
}

// ---------------------------------------------------------------------------
// Window exports (for inline onclick handlers in generated HTML)
// ---------------------------------------------------------------------------

window.toggleJobsPanel = toggleJobsPanel;
window.jobsBack = (...args) => withJobDetail(detail => detail.jobsBack(...args));
window.toggleJobStatus = (...args) => withJobDetail(detail => detail.toggleJobStatus(...args));
window.openJobConversation = openJobConversation;
window.appendJobMessage = (...args) => withJobDetail(detail => detail.appendJobMessage(...args));
window.openJobFromBreadcrumb = openJobFromBreadcrumb;
window.appendJobWatchdogAlert = appendJobWatchdogAlert;
window.sendJobMessage = (...args) => withJobDetail(detail => detail.sendJobMessage(...args));
window.cycleJobReplyTarget = (...args) => withJobDetail(detail => detail.cycleJobReplyTarget(...args));
window.startDeleteJobMessage = (...args) => withJobDetail(detail => detail.startDeleteJobMessage(...args));
window.confirmDeleteJobMessage = (...args) => withJobDetail(detail => detail.confirmDeleteJobMessage(...args));
window.cancelDeleteJobMessage = (...args) => withJobDetail(detail => detail.cancelDeleteJobMessage(...args));
window.acceptSuggestion = (...args) => withJobDetail(detail => detail.acceptSuggestion(...args));
window.dismissSuggestion = (...args) => withJobDetail(detail => detail.dismissSuggestion(...args));
window.deleteJobPermanent = deleteJobPermanent;
window.showDeleteJobModal = showDeleteJobModal;
window.closeDeleteJobModal = closeDeleteJobModal;
window.uploadJobImage = (...args) => withJobDetail(detail => detail.uploadJobImage(...args));
window.removeJobAttachment = (...args) => withJobDetail(detail => detail.removeJobAttachment(...args));
window.reorderJobWithinGroup = reorderJobWithinGroup;
window._collapseJobBreadcrumbs = _collapseJobBreadcrumbs;
window.syncJobUnreadCache = syncJobUnreadCache;
window.updateJobsBadge = updateJobsBadge;
window.renderJobsList = renderJobsList;
window.markJobRead = markJobRead;
window.handleJobEvent = handleJobEvent;

window.Jobs = {
    applyFilters: applyJobFilters,
    openSidebarJob, closeMainJob,
    onSidePanelClose() {
        if (mainJob) {
            mainJob.sideJobId = null;
            return;
        }
        jobDetail?.stopVoice();
        jobDetail?.saveJobScroll();
        window.closeJobMentionMenu?.();
    },
    sidebarItems: () => jobsData.filter(jobMatchesFilter).map(job => ({
        id: job.id, channel: job.channel || 'general', title: job.title,
        assignee: job.assignee || '', waiting_on: job.waiting_on || '',
        status: job.status, unread: jobUnread[job.id] || 0,
        reasons: jobAttention.reasons(job.id),
        selected: isViewingJob(job.id),
    })),
    init: _jobsInit,
    handleEscape: () => {
        if (mainJob && document.activeElement?.closest('.side-panel')) return false;
        return jobDetail?.handleJobEscape() ?? false;
    },
    saveScroll: () => jobDetail?.saveJobScroll(),
    stopVoice: () => jobDetail?.stopVoice(),
    refreshAgentOrder: rosterChanged => jobDetail?.refreshMentionOrder(rosterChanged),
};
