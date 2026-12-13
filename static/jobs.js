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
 *                    _lastMentionedAgent, _preserveScroll, startReply,
 *                    soundEnabled, playNotificationSound
 */

// ---------------------------------------------------------------------------
// Job state (moved from chat.js globals)
// ---------------------------------------------------------------------------

let jobsData = []; // all jobs from server
let activeJobId = null; // read by the classic attachment picker
let jobUnread = {}; // { job_id: unread_message_count }
let pendingDeleteJobId = null;
let archiveDeleteBatchIds = null; // Set<number> while client-side archive delete animation is active
let jobReorderMute = null; // { ids:Set<number>, channel, status, until:number, suppressed:boolean }
let jobReorderMuteTimer = null;
const pendingWatchdogActions = new Set();
const dismissedWatchdogAlerts = new Set();
const jobLinkParam = new URLSearchParams(window.location.search).get('job');
const linkedJobId = /^\d+$/.test(jobLinkParam ?? '') ? Number(jobLinkParam) : null;
let openInitialJob = null;
const jobAttention = window.createJobAttention({
    getJobs: () => jobsData,
    isViewing: id => activeJobId === id && !document.getElementById('jobs-panel')?.classList.contains('hidden'),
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
const proposalWriterOptions = [
    ['antigravity', 'Agy (Default)'],
    ['claude', 'Claude'],
    ['codex', 'Codex'],
];
// The page loads this file as a classic script. Load the scoped board once
// while keeping the panel and plugin entry points available at startup.
let jobsBoard;
const jobsBoardReady = import('./jobs/board.js?v=4').then(({ createJobsBoard }) => {
    jobsBoard = createJobsBoard({
        getJobs: () => jobsData,
        getUnread: id => jobUnread[id],
        attentionReasons: jobAttention.reasons,
        normalizeRecipient: _normalizeJobRecipient,
        openJobConversation,
        reorderJobWithinGroup,
        changeJobStatus: changeJobStatusFromBoard,
        deleteArchiveIds,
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
const jobDetailReady = import('./jobs/detail.js?v=4').then(({ createJobDetail }) => {
    jobDetail = createJobDetail({
        getJob: id => jobsData.find(job => job.id === id),
        onActiveJobChange: id => { activeJobId = id; },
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
        applyWaitUpdate: (previous, updated) => {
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
        el.innerHTML = `<span class="job-breadcrumb-link" onclick="openJobFromBreadcrumb(${actId})" title="Open job">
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
            color: cfg.color || 'var(--accent)',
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

function toggleJobsPanel(options) {
    window.toggleSidePanel('jobs', () => {
        jobDetail?.showJobsListView();
        const targets = jobAttention.attentionJobs();
        if (targets.length) withJobsBoard(board => board.revealAttention(targets));
        else renderJobsList();
    }, options);
}

const dismissedJobAttention = new Set();

function refreshJobAttention(newRequests = [], { render = true } = {}) {
    for (const id of newRequests) dismissedJobAttention.delete(id);
    const ids = jobAttention.attentionJobs();
    for (const id of dismissedJobAttention) if (!ids.includes(id)) dismissedJobAttention.delete(id);
    const toggle = document.getElementById('jobs-toggle');
    const back = document.querySelector('.jobs-back-btn');
    const notice = document.getElementById('jobs-attention-notice');
    const label = ids.map(id => `#${id}`).join(', ');
    for (const [button, base, tooltip] of [[toggle, 'Jobs', 'Jobs'], [back, 'Back to Jobs', 'Back to Jobs (Esc)']]) {
        if (!button) continue;
        const text = ids.length ? `${base} — ${label} needs your input` : base;
        button.classList.toggle('needs-you', ids.length > 0);
        button.title = ids.length ? text : tooltip;
        button.setAttribute('aria-label', text);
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
    const opening = targets.length > 0 && panel?.classList.contains('hidden');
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
    const panel = document.getElementById('jobs-panel');
    return Boolean(panel && !panel.classList.contains('hidden') && !activeJobId);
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
// Create job
// ---------------------------------------------------------------------------

function showCreateJob() {
    const list = document.getElementById('jobs-list');
    if (!list) return;
    // Remove existing form if any
    const existing = list.querySelector('.job-create-form');
    if (existing) { existing.remove(); return; }

    const form = document.createElement('div');
    form.className = 'job-create-form';
    form.innerHTML = `
        <input type="text" placeholder="Job title" class="job-create-title" maxlength="120" autofocus>
        <textarea placeholder="Description (optional)" class="job-create-body" maxlength="1000" rows="2"></textarea>
        <div class="job-create-actions">
            <button class="cancel-btn" onclick="this.closest('.job-create-form').remove()">Cancel</button>
            <button class="create-btn" onclick="submitCreateJob(this)">Create</button>
        </div>
    `;
    list.prepend(form);
    const titleInput = form.querySelector('.job-create-title');
    titleInput.focus();
    // Enter on title moves to body, Enter on empty body submits
    titleInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            form.querySelector('.job-create-body').focus();
        } else if (e.key === 'Escape') {
            form.remove();
        }
    });
    const bodyTA = form.querySelector('.job-create-body');
    bodyTA.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') form.remove();
    });
    bodyTA.addEventListener('input', () => {
        bodyTA.style.height = 'auto';
        bodyTA.style.height = bodyTA.scrollHeight + 'px';
    });
}

async function submitCreateJob(btn) {
    const form = btn.closest('.job-create-form');
    const titleInput = form.querySelector('.job-create-title');
    const title = titleInput.value.trim();
    if (!title) { titleInput.focus(); return; }
    const bodyInput = form.querySelector('.job-create-body');
    const jobBody = bodyInput ? bodyInput.value.trim() : '';

    try {
        const response = await fetch('/api/jobs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({
                title,
                body: jobBody,
                type: 'job',
                channel: window.activeChannel,
                created_by: window.username,
                assignee: window._lastMentionedAgent || '',
            }),
        });
        await window.requireOk(response);
        form.remove();
    } catch (e) {
        window.showActionError('Could not create job. Your text is still in the form.', e);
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
    if (['create', 'update', 'delete'].includes(action)) jobDetail?.renderWaiting();
    updateJobsBadge();
    const requests = jobAttention.sync(true);
    refreshJobAttention(requests, { render: false });
    if (requests.length && _isJobsListVisible()) return;
    // Re-render list if visible
    const panel = document.getElementById('jobs-panel');
    if (panel && !panel.classList.contains('hidden') && !activeJobId) {
        if (action === 'delete' && archiveDeleteBatchIds && archiveDeleteBatchIds.has(Number(data.id))) {
            return;
        }
        if (suppressListRender) return;
        renderJobsList();
    }
}

// ---------------------------------------------------------------------------
// Convert-to-Job Lightbox
// ---------------------------------------------------------------------------

function showConvertToJobModal(msgId) {
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!msgEl) return;
    const rawText = msgEl.dataset.rawText || '';

    let modal = document.getElementById('convert-job-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'convert-job-modal';
        modal.className = 'convert-job-modal hidden';
        modal.innerHTML = `
            <div class="convert-job-dialog">
                <h3 class="convert-job-title">Convert to Job</h3>
                <div class="convert-job-preview"></div>
                <label class="convert-job-label" for="convert-job-writer">Proposal Writer</label>
                <select id="convert-job-writer" class="convert-job-agent"></select>
                <div class="convert-job-actions">
                    <button class="convert-job-cancel">Cancel</button>
                    <button class="convert-job-confirm">Create Job</button>
                </div>
            </div>`;
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeConvertJobModal();
        });
        document.body.appendChild(modal);
    }

    modal.dataset.sourceMsgId = String(msgId);

    // Populate message preview
    const previewEl = modal.querySelector('.convert-job-preview');
    previewEl.replaceChildren(window.renderMarkdown(rawText.substring(0, 500)));

    const selectEl = modal.querySelector('.convert-job-agent');
    selectEl.innerHTML = '';
    for (const [name, label] of proposalWriterOptions) {
        const opt = document.createElement('option');
        opt.value = name;
        opt.textContent = label;
        selectEl.appendChild(opt);
    }
    selectEl.value = 'antigravity';

    // Wire buttons (clone to remove old listeners)
    const cancelBtn = modal.querySelector('.convert-job-cancel');
    const confirmBtn = modal.querySelector('.convert-job-confirm');
    const newCancel = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);
    const newConfirm = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirm, confirmBtn);

    newCancel.addEventListener('click', closeConvertJobModal);
    newConfirm.addEventListener('click', _doConvertToJob);

    modal.classList.remove('hidden');
    requestAnimationFrame(() => selectEl.focus());
}

async function _doConvertToJob() {
    const modal = document.getElementById('convert-job-modal');
    if (!modal) return;
    const writer = modal.querySelector('.convert-job-agent').value;
    const sourceMsgId = Number(modal.dataset.sourceMsgId);
    const button = modal.querySelector('.convert-job-confirm');
    if (button.disabled || !proposalWriterOptions.some(([value]) => value === writer)
        || !Number.isSafeInteger(sourceMsgId)) return;

    button.disabled = true;
    try {
        const result = await postJobAction('/api/jobs/proposal-requests', {
            writer_base: writer, source_msg_id: sourceMsgId,
        });
        window.showToast?.(result.status === 'queued' ? 'Proposal request queued.' : 'Proposal requested.');
        closeConvertJobModal();
    } catch (e) {
        window.showActionError('Could not create Job. Please try again.', e);
    } finally {
        button.disabled = false;
    }
}

async function postJobAction(path, body) {
    const response = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
        body: JSON.stringify(body),
    });
    await window.requireOk(response);
    return response.json();
}

function updateQuotaJobCard(job, reset) {
    const card = document.getElementById('job-quota-card');
    if (!card) return;
    const pause = job.quota_pause_card;
    const fallback = job.quota_fallback;
    card.hidden = !pause && !fallback;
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
    button.title = until > Date.now() / 1000
        ? 'Snooze watchdog (snoozed until ' + new Date(until * 1000).toLocaleString() + ')'
        : 'Snooze watchdog';
    button.setAttribute('aria-label', button.title);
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

function closeConvertJobModal() {
    const modal = document.getElementById('convert-job-modal');
    if (modal) modal.classList.add('hidden');
}

// ---------------------------------------------------------------------------
// Delete-Job Lightbox
// ---------------------------------------------------------------------------

function showDeleteJobModal(jobId) {
    let modal = document.getElementById('delete-job-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'delete-job-modal';
        modal.className = 'convert-job-modal hidden';
        modal.innerHTML = `
            <div class="convert-job-dialog delete-job-dialog">
                <h3 class="convert-job-title">Delete Job Permanently?</h3>
                <p class="convert-job-subtitle">This removes the job and its messages permanently. This cannot be undone.</p>
                <div class="delete-job-target"></div>
                <div class="convert-job-actions">
                    <button class="convert-job-cancel">Cancel</button>
                    <button class="delete-job-confirm">Delete</button>
                </div>
            </div>`;
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeDeleteJobModal();
        });
        document.body.appendChild(modal);
    }

    pendingDeleteJobId = jobId;
    const job = jobsData.find(a => a.id === jobId);
    const target = modal.querySelector('.delete-job-target');
    if (target) {
        const title = job?.title || `Job #${jobId}`;
        target.textContent = title;
    }

    const cancelBtn = modal.querySelector('.convert-job-cancel');
    const confirmBtn = modal.querySelector('.delete-job-confirm');
    const newCancel = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);
    const newConfirm = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirm, confirmBtn);
    newCancel.addEventListener('click', closeDeleteJobModal);
    newConfirm.addEventListener('click', confirmDeleteJobPermanent);

    modal.classList.remove('hidden');
    requestAnimationFrame(() => newConfirm.focus());
}

function closeDeleteJobModal() {
    const modal = document.getElementById('delete-job-modal');
    if (modal) modal.classList.add('hidden');
    pendingDeleteJobId = null;
}

function startJobFromMessage(msgId) {
    showConvertToJobModal(msgId);
}

// ---------------------------------------------------------------------------
// Proposal accept/dismiss/request-changes
// ---------------------------------------------------------------------------

async function acceptProposal(msgId) {
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!msgEl) return;
    const title = msgEl.dataset.proposalTitle;
    const body = msgEl.dataset.proposalBody;
    const proposalSender = msgEl.dataset.proposalSender;
    if (!title) return;

    try {
        const job = await postJobAction('/api/jobs', {
            title,
            body: body || '',
            type: 'job',
            channel: msgEl.dataset.channel || window.activeChannel,
            created_by: proposalSender,
            anchor_msg_id: msgId,
        });
        if (job && job.id) {
            // Update the proposal card to show "Accepted"
            const card = msgEl.querySelector('.proposal-card');
            if (card) {
                card.classList.add('proposal-resolved');
                const actions = card.querySelector('.proposal-actions');
                if (actions) actions.innerHTML = '<div class="proposal-status-resolved">Accepted</div>';
            }
            if (!jobsData.some(existing => existing.id === job.id)) jobsData.push(job);
            await openJobFromBreadcrumb(job.id);
        }
    } catch (e) {
        window.showActionError('Could not accept the proposal. Please try again.', e);
    }
}

async function dismissProposal(msgId) {
    // Demote on server — converts proposal to regular chat message
    try {
        await fetch(`/api/messages/${msgId}/demote`, {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
    } catch (e) {
        console.error('Failed to demote proposal:', e);
    }
}

async function requestChangesProposal(msgId) {
    // Demote proposal to chat message, then open a reply to it
    try {
        await fetch(`/api/messages/${msgId}/demote`, {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        // Wait briefly for WS edit event to re-render the message as chat
        setTimeout(() => window.startReply(msgId), 200);
    } catch (e) {
        console.error('Failed to request changes on proposal:', e);
    }
}

// ---------------------------------------------------------------------------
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
    const jobId = pendingDeleteJobId;
    if (!jobId) return;
    closeDeleteJobModal();
    try {
        const response = await fetch(`/api/jobs/${jobId}?permanent=true`, {
            method: 'DELETE',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        jobDetail?.forgetJobScroll(jobId);
        jobsData = jobsData.filter(a => a.id !== jobId);
        renderJobsList();
    } catch (e) {
        console.error('Failed to delete job:', e);
    }
}

// ---------------------------------------------------------------------------
// Archive trash helpers
// ---------------------------------------------------------------------------

async function deleteArchiveIds(ids, trashZone) {
    const normalizedIds = [...new Set(
        (ids || []).map(id => Number(id)).filter(id => Number.isFinite(id))
    )];
    if (normalizedIds.length === 0) return;
    const board = jobsBoard ?? await jobsBoardReady;
    if (!board) return;
    const prevTops = board.captureCardTops();
    archiveDeleteBatchIds = new Set(normalizedIds);
    const itemsContainer = trashZone.closest('.jobs-group-items');
    if (itemsContainer) {
        for (const id of normalizedIds) {
            const el = itemsContainer.querySelector(`.job-card[data-id="${id}"]`);
            if (el) el.classList.add('archive-removing');
        }
    }
    trashZone.classList.add('chomping');
    const deletedIds = [];
    for (const id of normalizedIds) {
        try {
            const resp = await fetch(`/api/jobs/${id}?permanent=true`, {
                method: 'DELETE',
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (resp.ok) deletedIds.push(id);
        } catch (err) { console.error('Failed to delete job:', err); }
    }
    if (deletedIds.length > 0) {
        const deletedSet = new Set(deletedIds);
        jobsData = jobsData.filter(a => !deletedSet.has(Number(a.id)));
        for (const id of deletedIds) {
            jobDetail?.forgetJobScroll(id);
            delete jobUnread[id];
        }
        renderJobsList();
        board.animateReflow(prevTops);
        updateJobsBadge();
    }
    setTimeout(() => { trashZone.classList.remove('chomping'); }, 500);
    setTimeout(() => { archiveDeleteBatchIds = null; }, 1200);
}

// ---------------------------------------------------------------------------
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
    jobDetail?.renderWaiting();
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
window.showCreateJob = showCreateJob;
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
window.startJobFromMessage = startJobFromMessage;
window.acceptProposal = acceptProposal;
window.dismissProposal = dismissProposal;
window.requestChangesProposal = requestChangesProposal;
window.acceptSuggestion = (...args) => withJobDetail(detail => detail.acceptSuggestion(...args));
window.dismissSuggestion = (...args) => withJobDetail(detail => detail.dismissSuggestion(...args));
window.deleteJobPermanent = deleteJobPermanent;
window.showDeleteJobModal = showDeleteJobModal;
window.closeDeleteJobModal = closeDeleteJobModal;
window.submitCreateJob = submitCreateJob;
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
    init: _jobsInit,
    handleEscape: () => jobDetail?.handleJobEscape() ?? false,
    saveScroll: () => jobDetail?.saveJobScroll(),
    refreshAgentOrder: rosterChanged => jobDetail?.refreshMentionOrder(rosterChanged),
};
