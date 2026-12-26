/**
 * jobs.js -- Jobs panel UI module
 *
 * Extracted from chat.js (PR 3 of monolith breakup).
 * Depends on core.js (Hub) and store.js (Store) loaded first.
 *
 * Coordinates the board, details, attention and watchdog modules.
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
const jobLinkParam = new URLSearchParams(window.location.search).get('job');
const linkedJobId = /^\d+$/.test(jobLinkParam ?? '') ? Number(jobLinkParam) : null;
let openInitialJob = null;
let mainJob = null;
let jobsEnabled = true;
let jobCustomizationEnabled = false;

// All Job requests, including callbacks left over from a previous view, check
// the current setting immediately before dispatch.
async function fetchJob(path, options) {
    if (!jobsEnabled) throw new Error('Jobs is off in this room');
    return fetch(path, options);
}

function renderUnavailableJob() {
    if (!mainJob || jobsEnabled) return;
    const id = mainJob.id;
    const draft = jobDetail?.draftPreview(id) ?? { text: '', files: [] };
    const saved = Boolean(draft.text || draft.files.length);
    document.getElementById('jobs-off-id').textContent = 'Job #' + id;
    document.getElementById('jobs-off-summary').textContent = saved
        ? `Your reply is saved with Job #${id}. Nothing was sent to the channel.`
        : `Job #${id} is unavailable. Nothing was sent to the channel.`;
    document.getElementById('jobs-off-draft').hidden = !saved;
    document.getElementById('jobs-off-resume').hidden = !saved;
    document.getElementById('jobs-off-label').textContent = 'Unsent reply · Job #' + id;
    document.getElementById('jobs-off-text').textContent = draft.text;
    document.getElementById('jobs-off-files').replaceChildren(...draft.files.map(file => {
        const li = document.createElement('li');
        li.textContent = file.name;
        return li;
    }));
    const copy = document.getElementById('jobs-copy');
    copy.hidden = !draft.text;
    copy.textContent = 'Copy text';
    copy.onclick = async () => {
        try {
            await navigator.clipboard.writeText(draft.text);
            copy.textContent = 'Copied';
        } catch { copy.textContent = 'Select text to copy'; }
    };
    const back = document.getElementById('jobs-return');
    back.textContent = 'Return to #' + (window.activeChannel || 'general');
    back.onclick = closeMainJob;
}

function pauseJob() {
    window.chatComposer.voice.stopVoice(false);
    window.chatComposer.menus.hideMentionMenu();
    document.body.classList.add('job-paused');
    document.getElementById('chat-composer').inert = true;
    document.getElementById('jobs-conversation-view').inert = true;
    document.getElementById('jobs-unavailable').hidden = false;
    renderUnavailableJob();
    document.getElementById('jobs-return').focus();
}

function clearJobPause() {
    document.body.classList.remove('job-paused');
    document.getElementById('chat-composer').inert = false;
    document.getElementById('jobs-conversation-view').inert = false;
    document.getElementById('jobs-unavailable').hidden = true;
}

function resumePausedJob() {
    if (!jobsEnabled || !mainJob || !document.body.classList.contains('job-paused')) return;
    if (!jobsData.some(job => job.id === mainJob.id)) return;
    clearJobPause();
    const id = mainJob.id;
    withJobDetail(detail => {
        if (jobsEnabled && mainJob?.id === id) return detail.openJobConversation(id);
    });
}

function setJobsEnabled(enabled) {
    if (enabled === jobsEnabled) return;
    jobsEnabled = enabled;
    if (!enabled) jobDetail?.closeInspector();
    if (!enabled) document.getElementById('job-customization')?.close();
    document.body.classList.toggle('jobs-off', !enabled);
    if (!enabled) {
        jobTools?.close();
        if (jobFilterPanel.matches(':popover-open')) closeJobFilter(false);
        closeDeleteJobModal();
        if (!document.getElementById('jobs-panel').inert) window.setSidePanelOpen('inbox');
        if (mainJob) pauseJob();
        else if (openInitialJob) {
            openInitialJob = null;
            window.setSidePanelOpen('inbox');
            openSidebarJob(linkedJobId);
        }
        _unhideResolvedBreadcrumbs();
        document.getElementById('job-attention-status').textContent = '';
    } else {
        resumePausedJob();
        refreshJobAttention();
        renderJobsList();
    }
    refreshSidebarJobs();
    window.chatComposer?.updateSendButton();
}

Hub.on('settings', event => {
    setJobsEnabled(event.data?.jobs_enabled !== false);
    // Only the isolated room mounts the customization API.
    jobCustomizationEnabled = event.data?.job_customization_enabled === true;
    const button = document.getElementById('jobs-customize');
    if (button) button.hidden = !jobCustomizationEnabled;
    if (!jobCustomizationEnabled) document.getElementById('job-customization')?.close();
});

function isViewingJob(id) {
    return activeJobId === id && !document.body.classList.contains('inspecting-job')
        && !document.getElementById('jobs-conversation-view').closest('.hidden, [hidden], [inert]');
}

const jobAttention = window.createJobAttention({
    getJobs: () => jobsEnabled ? jobsData : [],
    isViewing: isViewingJob,
    onChange: refreshJobAttention,
    lookupDecision: async id => {
        const response = await fetchJob(`/api/messages/${id}`, {
            cache: 'no-store', headers: window.sessionHeaders(),
        });
        if (response.status === 404) return null;
        if (!response.ok) throw new Error(`Could not load decision #${id}`);
        return response.json();
    },
});
// The page loads this file as a classic script. Load the scoped board once
// while keeping the panel and plugin entry points available at startup.
let jobTools;
const toolsReady = import('./jobs/tools.js').then(({ createJobTools, canClose }) => {
    jobTools = createJobTools({
        getJobs: () => jobsData,
        getPeople: getJobRecipientOptions,
        postJobAction,
        onUpdate: job => handleJobEvent(jobsData.some(item => item.id === job.id) ? 'update' : 'create', job),
    });
    const host = document.getElementById('jobs-panel-tools')
        || document.querySelector('#jobs-list-view .side-panel-header');
    for (const [key, label] of [['events', 'Events'], ['newJob', 'New Job']]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'job-tool-trigger';
        button.textContent = label;
        button.onclick = () => window.Jobs[key]();
        host.append(button);
    }
    return { ...jobTools, canClose };
});

let jobsBoard;
const jobsBoardReady = import('./jobs/board.js?v=14').then(({ createJobsBoard }) => {
    jobsBoard = createJobsBoard({
        getJobs: () => jobsData,
        getUnread: id => jobUnread[id],
        attentionReasons: jobAttention.reasons,
        jobFilter: () => jobFilters.size ? jobMatchesFilter : null,
        normalizeRecipient: _normalizeJobRecipient,
        openJobConversation: (id, mentionTarget) => openSidebarJob(id, { mentionTarget }),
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
const jobDetailReady = import('./jobs/detail.js?v=29').then(({ createJobDetail }) => {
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

function openJobConversation(jobId, mentionTarget, options) {
    return openSidebarJob(jobId, { ...options, mentionTarget });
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
    if (jobsEnabled && actId && !jobsData.some(a => a.id === actId)) {
        el.style.display = 'none';
        el.dataset.hiddenReason = 'no-job-data';
    }
    if (actId) {
        el.innerHTML = `<span class="job-breadcrumb-link" onclick="openJobFromBreadcrumb(${actId})">
            <svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" style="vertical-align:-2px;margin-right:4px;opacity:0.6"><rect x="2" y="1" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/><rect x="9" y="8" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
            New job: <em>${window.escapeHtml(msg.text.replace('Job created: ', ''))}</em><span class="job-off-tag"> · Unavailable</span></span>`;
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
        if (m && (!jobsEnabled || validIds.has(Number(m[1])))) {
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
    renderJobsBadge();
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
    if (!jobsEnabled) return;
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
    document.getElementById('job-destination').textContent = 'Replying in Job #' + id;
}

// Keep the channel draft outside the shared field while a Job owns it.
function openSidebarJob(id, { focus = true, mentionTarget, reveal } = {}) {
    if (!jobsEnabled && (mainJob || !Number.isSafeInteger(id) || id <= 0)) return;
    if (jobsEnabled && !jobsData.some(job => job.id === id)) return;
    if (!mainJob) {
        const timeline = document.getElementById('timeline');
        const host = document.getElementById('main-job-view');
        const conversation = document.getElementById('jobs-conversation-view');
        const input = document.getElementById('input');
        window.chatComposer.voice.stopVoice(false);
        window.chatComposer.mentions.switchChannel();
        mainJob = { scroll: timeline.scrollTop, draft: input.value, placeholder: input.placeholder };
        input.value = '';
        document.getElementById('input-row').before(conversation.querySelector('.jobs-conv-input'));
        host.append(conversation);
        host.hidden = host.inert = false;
        timeline.inert = true;
        document.body.classList.add('main-job');
        document.getElementById('main-job-return').textContent = '#' + (window.activeChannel || 'general');
    }
    if (!mentionTarget && mainJob.id === id && isViewingJob(id)) return;
    setMainJobDestination(id);
    if (!jobsEnabled) return pauseJob();
    clearJobPause();
    window.chatComposer.updateSendButton();
    const requested = mainJob;
    return withJobDetail(detail => {
        if (!jobsEnabled || requested !== mainJob || requested.id !== id) return;
        return detail.openJobConversation(id, mentionTarget, { focus, reveal });
    });
}

function closeMainJob() {
    if (!mainJob) return false;
    clearJobPause();
    const { id, scroll } = mainJob;
    const host = document.getElementById('main-job-view');
    const panel = document.getElementById('jobs-panel');
    const timeline = document.getElementById('timeline');
    jobDetail?.showJobsListView();
    const conversation = document.getElementById('jobs-conversation-view');
    conversation.append(document.querySelector('#chat-composer .jobs-conv-input'));
    document.getElementById('job-destination').textContent = '';
    panel.append(conversation);
    host.hidden = host.inert = true;
    const input = document.getElementById('input');
    input.value = mainJob.draft;
    input.placeholder = mainJob.placeholder;
    input.classList.remove('job-starter-prefill');
    mainJob = null;
    document.body.classList.remove('main-job');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    document.getElementById('main-job-return').textContent = '';
    timeline.inert = false;
    timeline.scrollTop = scroll;
    refreshJobAttention([], { render: false });
    const entry = document.querySelector('.sidebar-job-open[data-job-id="' + id + '"]');
    (entry || document.getElementById('input')).focus({ preventScroll: true });
    return true;
}

document.getElementById('sidebar-show-jobs').onclick = () => {
    if (!jobsEnabled) return;
    window._preserveScroll(() => window.setSidePanelOpen('jobs', { remember: true }));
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
    if (!jobsEnabled) return;
    window.toggleSidePanel('jobs', () => {
        if (!mainJob) jobDetail?.showJobsListView();
        const targets = jobAttention.attentionJobs();
        if (targets.length) withJobsBoard(board => board.revealAttention(targets));
        else renderJobsList();
    }, options);
}

const dismissedJobAttention = new Set();

function refreshJobAttention(newRequests = [], { render = true } = {}) {
    if (!jobsEnabled) return;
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
    if (_isJobsListVisible()) {
        if (targets.length) withJobsBoard(board => board.revealAttention(targets));
        else if (render) renderJobsList();
    }
    if (targets.length) {
        const status = document.getElementById('job-attention-status');
        if (status) status.textContent = targets.map(id =>
            `Job #${id} needs your input: ${jobAttention.reasons(id).join(', ')}.`
        ).join(' ');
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
    const resp = await fetchJob('/api/jobs/reorder', {
        method: 'POST',
        headers: window.jsonSessionHeaders(),
        body: JSON.stringify({ status, ordered_ids: orderedIds }),
    });
    if (!resp.ok) {
        throw new Error(`Failed to persist order: ${resp.status}`);
    }
}

async function reorderJobWithinGroup(status, draggedId, targetId, insertAfter) {
    if (!jobsEnabled) return;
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
            const resp = await fetchJob('/api/jobs', {
                headers: window.sessionHeaders(),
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
    if (!jobsEnabled) return;
    const target = jobsData.find(job => String(job.id) === String(jobId));
    if (status === 'archived' && !await window.Jobs.canClose(target)) {
        jobsBoard.flipRender();
        return;
    }
    try {
        const response = await fetchJob(`/api/jobs/${jobId}`, {
            method: 'PATCH',
            headers: window.jsonSessionHeaders(),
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
    if (!jobsEnabled) return;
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

        // Keep the hidden thread current without acknowledging it behind Inspect.
        if (isViewingThis) jobDetail.appendLiveMessage(data.message);
        if (isViewingThis && isViewingJob(data.job_id)) {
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
    if (['update', 'delete'].includes(action)) jobTools?.changed(action, data.id);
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
    const response = await fetchJob(path, {
        method: 'POST',
        headers: window.jsonSessionHeaders(),
        body: JSON.stringify(body),
    });
    await window.requireOk(response);
    return response.json();
}

const { updateJobWatchdogHeader, appendJobWatchdogAlert, bindHeader, onAgentStatus } =
    window.createJobWatchdog({
        findJob: id => jobsData.find(job => job.id === id),
        activeId: () => activeJobId,
        postJobAction,
        openJobFromBreadcrumb,
        refreshBoard: () => { if (_isJobsListVisible()) renderJobsList(); },
    });
Hub.on('status', event => { if (jobsEnabled) onAgentStatus(event); });

// Delete-Job Lightbox
// ---------------------------------------------------------------------------

function showDeleteJobModal(jobId) {
    if (!jobsEnabled) return;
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
    if (!jobsEnabled) return openSidebarJob(jobId);
    if (!job) return;
    window._preserveScroll(() => window.setSidePanelOpen('jobs', { remember: true }));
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
        const response = await fetchJob(`/api/jobs/${jobId}?permanent=true`, {
            method: 'DELETE',
            headers: window.sessionHeaders(),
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
}

function renderJobsBadge() {
    const badge = document.getElementById('jobs-badge');
    if (!badge) return;
    const total = jobsData.filter(jobMatchesFilter).length;
    badge.textContent = String(total);
    badge.classList.toggle('hidden', total === 0);
}

function markJobRead(jobId) {
    if (!jobsEnabled) return;
    if (jobId == null || (activeJobId === jobId && document.body.classList.contains('inspecting-job'))) return;
    jobUnread[jobId] = 0;
    document.querySelector(`#jobs-list .job-card[data-id="${CSS.escape(String(jobId))}"] .job-unread-dot`)?.remove();
    updateJobsBadge();
    jobAttention.markRead(jobId);
    refreshJobAttention(jobAttention.sync(), { render: false });
}

// ---------------------------------------------------------------------------
// Hub subscriptions -- handle job WebSocket events
// ---------------------------------------------------------------------------

Hub.on('jobs', function (event) {
    if (!jobsEnabled) return;
    jobsData = event.data || [];
    for (const job of jobsData) jobAttention.seedThread(job);
    refreshJobAttention(jobAttention.sync(false, { refreshDecisions: true }), { render: false });
    const extantIds = new Set(jobsData.map(job => job.id));
    resumePausedJob();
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
    bindHeader();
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
    get enabled() { return jobsEnabled; },
    get customizationEnabled() { return jobCustomizationEnabled; },
    async customize() {
        if (!jobsEnabled || !jobCustomizationEnabled) return;
        const { openCustomization } = await import('./jobs/customization.js');
        if (jobCustomizationEnabled) openCustomization(activeChannel);
    },
    fetchJob, renderUnavailableJob,
    newJob: async () => jobsEnabled && (await toolsReady).newJob(),
    events: async () => jobsEnabled && (await toolsReady).events(),
    review: async id => jobsEnabled && (await toolsReady).review(id),
    canClose: async job => jobsEnabled && (await toolsReady).canClose(job),
    canSend: text => jobsEnabled && !!mainJob && mainJob.id === activeJobId && !!jobDetail?.canSendJob(text),
    applyFilters: applyJobFilters,
    openSidebarJob, closeMainJob,
    onSidePanelLeave() {
        if (mainJob) return;
        jobDetail?.stopVoice();
        jobDetail?.saveJobScroll();
    },
    sidebarItems: () => !jobsEnabled ? [] : jobsData.filter(jobMatchesFilter).map(job => ({
        id: job.id, channel: job.channel || 'general', title: job.title,
        assignee: job.assignee || '', waiting_on: job.waiting_on || '',
        status: job.status, unread: jobUnread[job.id] || 0,
        reasons: jobAttention.reasons(job.id),
        selected: isViewingJob(job.id),
    })),
    init: _jobsInit,
    handleEscape: () => {
        if (!jobsEnabled) return false;
        if (mainJob && document.activeElement?.closest('.side-panel')) return false;
        return jobDetail?.handleJobEscape() ?? false;
    },
    saveScroll: () => jobDetail?.saveJobScroll(),
    stopVoice: () => jobDetail?.stopVoice(),
};
