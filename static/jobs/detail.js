import { draftRecipients } from '../composer/mentions.js?v=8';
import { comparePersonOptions } from '../composer/menus.js';
import { createJobScroll } from './scroll.js';
import { createJobThread } from './thread.js?v=10';
import { jobIsActive, waitingOptions, waitingSelection } from './waiting.js?v=3';

const jobStates = [
    { value: 'open', label: 'To Do' },
    { value: 'done', label: 'Active' },
    { value: 'archived', label: 'Closed' },
];

function createHeaderListbox(trigger, getOptions, selectOption, onOpen) {
    const listbox = document.getElementById(trigger.getAttribute('aria-controls'));

    function close(restoreFocus = false) {
        if (listbox.hidden) return false;
        listbox.hidden = true;
        trigger.setAttribute('aria-expanded', 'false');
        if (restoreFocus) trigger.focus({ preventScroll: true });
        return true;
    }

    function open(last = false) {
        if (trigger.disabled) return;
        onOpen();
        listbox.replaceChildren();
        let currentGroup;
        let container = listbox;
        const { options, selected } = getOptions();
        for (const { value, label, group, description, disabled } of options) {
            if (group !== currentGroup) {
                currentGroup = group;
                container = document.createElement('div');
                container.className = 'job-detail-option-group';
                container.setAttribute('role', 'group');
                container.setAttribute('aria-label', group);
                const heading = document.createElement('div');
                heading.className = 'job-detail-option-label';
                heading.setAttribute('aria-hidden', 'true');
                heading.textContent = group;
                container.append(heading);
                listbox.append(container);
            }

            const option = document.createElement('div');
            option.setAttribute('role', 'option');
            option.setAttribute('aria-selected', String(value === selected));
            option.tabIndex = -1;
            option.dataset.value = value;
            option.textContent = label;
            if (description) {
                option.dataset.hint = description;
                option.setAttribute('aria-description', description);
            }
            if (disabled) option.setAttribute('aria-disabled', 'true');
            container.append(option);
        }
        const offset = Math.min(trigger.offsetLeft, Math.max(0, trigger.parentElement.clientWidth - 160));
        listbox.style.setProperty('--job-dropdown-offset', `${offset}px`);
        trigger.setAttribute('aria-expanded', 'true');
        listbox.hidden = false;
        const available = enabledOptions();
        (available.find(option => option.dataset.value === selected) || available.at(last ? -1 : 0))?.focus();
    }

    function enabledOptions() {
        return [...listbox.querySelectorAll('[role="option"]:not([aria-disabled])')];
    }

    async function choose(option) {
        if (!option || option.hasAttribute('aria-disabled') || listbox.getAttribute('aria-busy') === 'true') return;
        const value = option.dataset.value;
        const choice = getOptions().options.find(item => item.value === value && !item.disabled);
        if (!choice) return;
        listbox.setAttribute('aria-busy', 'true');
        try {
            if (await selectOption(choice) && listbox.contains(option) && !listbox.hidden) close(true);
        } finally {
            listbox.removeAttribute('aria-busy');
        }
    }

    trigger.onclick = () => { if (!close(true)) open(); };
    trigger.onkeydown = event => {
        if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
        event.preventDefault();
        if (listbox.hidden) open(event.key === 'ArrowUp');
    };
    listbox.onclick = event => choose(event.target.closest('[role="option"]'));
    listbox.onkeydown = event => {
        if (event.key === 'Escape') {
            event.preventDefault();
            event.stopPropagation();
            close(true);
            return;
        }
        const options = enabledOptions();
        const index = options.indexOf(document.activeElement);
        switch (event.key) {
            case 'ArrowDown': options[Math.min(index + 1, options.length - 1)]?.focus(); break;
            case 'ArrowUp': options[Math.max(index - 1, 0)]?.focus(); break;
            case 'Home': options[0]?.focus(); break;
            case 'End': options.at(-1)?.focus(); break;
            case ' ':
            case 'Enter': choose(document.activeElement); break;
            default: return;
        }
        event.preventDefault();
        event.stopPropagation();
    };
    listbox.addEventListener('focusout', event => {
        if (!listbox.contains(event.relatedTarget) && event.relatedTarget !== trigger) close();
    });
    document.addEventListener('pointerdown', event => {
        if (event.target !== trigger && !listbox.contains(event.target)) close();
    });
    return { close };
}

// The shell owns the Job records and list. This controller owns the selected
// Job, conversation, draft state and the transition back to the board.
import { createInspector } from './inspector.js';

export function createJobDetail({
    getJob, onActiveJobChange, markJobRead, renderJobsList, restoreBoardFocus,
    getJobRecipientOptions, normalizeRecipient: _normalizeJobRecipient,
    attachmentMarkup,
    updateJobWatchdogHeader, postJobAction, getJobs, applyJobUpdate,
}) {
    let activeJobId = null;
    const closeInspector = createInspector(() => activeJobId);
    const jobReplyTargets = {}; // { job_id: default agent recipient }
    const jobDrafts = new Map();
    let messageReply = null;
    const replyPreview = document.createElement('div');
    replyPreview.className = 'job-message-reply';
    replyPreview.hidden = true;
    replyPreview.innerHTML = '<span class="job-message-reply-text"></span>'
        + '<button type="button" data-hint="Cancel reply" aria-label="Cancel reply">×</button>';
    const jobDraftMentions = new Map(); // range of the mention inserted by a Job pill
    const jobAttachmentDrafts = new Map();
    let jobOpenRequest = 0;
    const jobUploads = new Map();
    const headerPickers = [];
    const pendingHeaderUpdates = new Set();
    const stopVoice = () => window.chatComposer.voice.stopVoice(false);
    const scroll = createJobScroll();
    const thread = createJobThread({
        getActiveJobId: () => activeJobId, getJob, scroll, attachmentMarkup, startReply: startMessageReply,
    });

    function setupJobsInput() {
        const input = document.getElementById('input');
        let beforeEdit;
        input.addEventListener('beforeinput', () => { beforeEdit = input.value; });
        input.addEventListener('input', () => {
            trackJobDraftMention(beforeEdit, input.value);
            beforeEdit = undefined;
            input.classList.remove('job-starter-prefill');
        });
        const clearStarter = () => {
            if (input.classList.contains('job-starter-prefill')) setJobInput(input, '');
        };
        input.addEventListener('focus', clearStarter);
        input.addEventListener('click', clearStarter);
    }

    function trackJobDraftMention(before, after) {
        const auto = jobDraftMentions.get(activeJobId);
        if (!auto) return;
        const end = auto.start + auto.text.length;
        // Keep tracking the generated mention when a user edits on either side of it.
        if (after.slice(auto.start, end) === auto.text && (!before || after.startsWith(before.slice(0, end)))) return;
        if (before && after.endsWith(before.slice(auto.start))) {
            auto.start += after.length - before.length;
        } else {
            jobDraftMentions.delete(activeJobId);
        }
    }

    function resizeJobInput(input) {
        updateJobSend();
        input.style.height = 'auto';
        input.style.height = Math.min(input.scrollHeight, 120) + 'px';
    }

    function setJobInput(input, text, starter = false) {
        input.value = text;
        window.chatComposer.menus.updateSlashMenu('');
        window.chatComposer.menus.hideMentionMenu();
        input.placeholder = starter ? 'Send to assign · click to edit' : 'Message...';
        input.classList.toggle('job-starter-prefill', starter);
        resizeJobInput(input);
    }

    function saveJobDraft() {
        if (activeJobId === null) return;
        const input = document.getElementById('input');
        if (input.value && !input.classList.contains('job-starter-prefill')) {
            jobDrafts.set(activeJobId, input.value);
        } else {
            jobDrafts.delete(activeJobId);
            jobDraftMentions.delete(activeJobId);
        }
    }

    function _extractJobMentionTargets(text) {
        const { targets } = draftRecipients(text);
        return getJobRecipientOptions().map(o => o.name).filter(name => targets.has(name.toLowerCase()));
    }

    function draftPreview(id) {
        const input = document.getElementById('input');
        const text = activeJobId === id
            ? (input.classList.contains('job-starter-prefill') ? '' : input.value)
            : jobDrafts.get(id) ?? '';
        return { text, files: jobAttachmentDrafts.get(id) ?? [] };
    }

    function canSendJob(text) {
        return window.Jobs.enabled && activeJobId && !jobUploads.has(activeJobId) &&
            window.chatComposer.mentions.addressed(text);
    }

    function updateJobSend() { window.chatComposer.updateSendButton(); }

    function resolveJobDefaultRecipient(job, messages = []) {
        const opts = getJobRecipientOptions();
        if (opts.length === 0) return '';
        const hasStored = job && Object.prototype.hasOwnProperty.call(jobReplyTargets, job.id);
        if (hasStored) {
            const stored = jobReplyTargets[job.id];
            if (stored === null) return '';
            const normalized = _normalizeJobRecipient(stored, opts);
            if (normalized) return normalized;
        }

        // New/empty jobs should start un-targeted.
        if (!messages || messages.length === 0) return '';

        // For active threads with history, infer from last non-self agent sender.
        for (let i = messages.length - 1; i >= 0; i--) {
            const sender = String(messages[i]?.sender || '');
            if (!sender || sender.toLowerCase() === window.username.toLowerCase()) continue;
            const normalized = _normalizeJobRecipient(sender, opts);
            if (normalized) return normalized;
        }

        // Fallback to assignee if present and valid.
        const assignee = _normalizeJobRecipient(job?.assignee || '', opts);
        if (assignee) return assignee;
        return '';
    }

    function addressDraft(jobId, draft, mentionTarget) {
        const previous = jobDraftMentions.get(jobId);
        if (previous && draft.startsWith(previous.text, previous.start)) {
            draft = draft.slice(0, previous.start) + draft.slice(previous.start + previous.text.length);
        }
        jobDraftMentions.delete(jobId);
        if (!_extractJobMentionTargets(draft).includes(mentionTarget)) {
            const prefix = `@${mentionTarget} `;
            draft = prefix + draft;
            jobDraftMentions.set(jobId, { start: 0, text: prefix });
        }
        return draft;
    }

    async function openJobConversation(jobId, mentionTarget = '', { focus = true, reveal } = {}) {
        const job = getJob(jobId);
        if (!job) return;
        closeInspector();
        const request = ++jobOpenRequest;
        if (jobId !== activeJobId) clearMessageReply();
        stopVoice();
        thread.cancelDelete();
        saveJobDraft();
        scroll.save(activeJobId);
        closeHeaderPicker();
        showHeaderError();
        activeJobId = jobId;
        onActiveJobChange(jobId);
        markJobRead(jobId);

        const convView = document.getElementById('jobs-conversation-view');
        const jobInput = document.getElementById('input');
        let draft = jobDrafts.get(jobId) ?? '';
        if (mentionTarget) {
            draft = addressDraft(jobId, draft, mentionTarget);
        }
        setJobInput(jobInput, draft);
        document.getElementById('job-attachment-status').textContent = '';
        renderJobAttachments();
        // Prepare content while conv view is still hidden
        // Set header — click to edit title inline
        const titleEl = document.getElementById('jobs-conv-title');
        titleEl.textContent = job.title;
        titleEl.onclick = () => startEditJobTitle(getJob(activeJobId), titleEl);
        renderHeader();
        document.getElementById('job-reopen-form').hidden = true;
        updateJobReopenAction(job);
        updateJobWatchdogHeader(job, true);

        // Render unified brief card header
        let briefEl = convView.querySelector('.job-brief-card');
        if (briefEl) briefEl.remove();
        let legacyBody = convView.querySelector('.job-body-brief');
        if (legacyBody) legacyBody.remove();
        let legacyPinned = convView.querySelector('.job-pinned-msg');
        if (legacyPinned) legacyPinned.remove();

        if (job.body) {
            briefEl = document.createElement('div');
            briefEl.className = 'job-brief-card';
            const briefText = document.createElement('div');
            briefText.className = 'job-brief-text';
            briefText.append(window.renderMarkdown(job.body));
            briefEl.append(briefText);
            convView.querySelector('.jobs-conv-scroll').before(briefEl);
        }

        document.getElementById('jobs-conv-message-content').replaceChildren();
        convView.classList.remove('hidden');
        const messages = await thread.load(jobId);
        if (!window.Jobs.enabled || activeJobId !== jobId || request !== jobOpenRequest) return;
        if (reveal) {
            if (!messages || !reveal()) {
                window.Jobs.closeMainJob();
                return;
            }
        } else if (convView.parentElement.inert) {
            return;
        }
        const target = mentionTarget || resolveJobDefaultRecipient(job, messages ?? []);
        if (target) jobReplyTargets[jobId] = target;
        markJobRead(jobId);
        updateJobSend();

        // Pre-fill starter text for empty jobs
        const msgCount = (messages ?? job.messages ?? []).filter(m => !m?.deleted).length;
        if (!mentionTarget && msgCount === 0 && target && !jobInput.value) {
            setJobInput(jobInput, `@${target} start this job`, true);
        } else {
            resizeJobInput(jobInput);
            if (mentionTarget) jobInput.setSelectionRange(jobInput.value.length, jobInput.value.length);
        }
        if (focus) {
            const focusTarget = mentionTarget ? jobInput : convView.querySelector('.jobs-back-btn');
            focusTarget.focus({ preventScroll: true });
        }
        const viewport = document.getElementById('jobs-conv-messages');
        scroll.restore(viewport, jobId, Boolean(messages));
        return true;
    }

    async function sendJobMessage() {
        const jobId = activeJobId;
        if (!jobId) return;
        const input = document.getElementById('input');
        const reply = messageReply;
        const { draft, payload } = window.chatComposer.captureDraft(jobAttachmentDrafts.get(jobId) ?? [], reply);
        const { text, attachments } = payload;
        if (reply) payload.reply_job_uid = reply.jobUid;
        if (!canSendJob(text)) return;
        const [first] = _extractJobMentionTargets(text);
        if (first) jobReplyTargets[activeJobId] = first;

        try {
            const resp = await window.Jobs.fetchJob(`/api/jobs/${jobId}/messages`, {
                method: 'POST',
                headers: window.jsonSessionHeaders(),
                body: JSON.stringify(payload),
            });
            if (resp.status === 409 && reply) {
                if (messageReply === reply) {
                    replyError.textContent = 'Cannot reply: original message is unavailable.';
                }
                return;
            }
            await window.requireOk(resp);
            if (resp.ok) {
                if (messageReply === reply) clearMessageReply();
                const currentDraft = activeJobId === jobId ? input.value : jobDrafts.get(jobId);
                if (currentDraft === draft) {
                    jobDrafts.delete(jobId);
                    jobDraftMentions.delete(jobId);
                    if (activeJobId === jobId) {
                        setJobInput(input, '');
                        window.chatComposer.voice.restartVoiceAfterEdit();
                    }
                }
                const remaining = jobAttachmentDrafts.get(jobId)?.filter(att => !attachments.includes(att));
                if (remaining?.length) jobAttachmentDrafts.set(jobId, remaining);
                else jobAttachmentDrafts.delete(jobId);
                if (activeJobId === jobId) {
                    renderJobAttachments();
                    updateJobSend();
                }
            }
        } catch (e) {
            window.showActionError('Could not send job message. Your text and attachments are still available.', e);
        }
    }

    async function uploadJobImage(file, jobId = activeJobId) {
        if (!window.Jobs.enabled || !activeJobId) return;
        if (jobId !== activeJobId) return `${file.name}: job changed. Please attach the file again.`;
        const status = document.getElementById('job-attachment-status');
        const uid = getJob(jobId)?.uid;
        jobUploads.set(jobId, (jobUploads.get(jobId) || 0) + 1);
        const current = () => activeJobId === jobId && getJob(jobId)?.uid === uid;
        try {
            return await window.chatComposer.uploads.uploadToDraft(file, status, current, data => {
                const job = getJob(jobId);
                if (!job || job.uid !== uid) return;
                const attachments = jobAttachmentDrafts.get(jobId) ?? [];
                jobAttachmentDrafts.set(jobId, [...attachments, data]);
                if (current()) renderJobAttachments();
            });
        } finally {
            const pending = jobUploads.get(jobId) - 1;
            if (pending) jobUploads.set(jobId, pending);
            else jobUploads.delete(jobId);
            updateJobSend();
        }
    }

    function renderJobAttachments() {
        const container = document.getElementById('job-attachments');
        if (!container) return;
        window.Jobs.renderUnavailableJob();
        window.chatComposer.uploads.renderPreviews(container, jobAttachmentDrafts.get(activeJobId) ?? [], removeJobAttachment);
    }

    function removeJobAttachment(index) {
        const attachments = jobAttachmentDrafts.get(activeJobId)?.filter((_, i) => i !== index);
        if (attachments?.length) jobAttachmentDrafts.set(activeJobId, attachments);
        else jobAttachmentDrafts.delete(activeJobId);
        renderJobAttachments();
    }

    // ---------------------------------------------------------------------------
    // Job title editing and status toggles
    // ---------------------------------------------------------------------------

    function startEditJobTitle(job, titleEl) {
        if (!job || titleEl.querySelector('input')) return;
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'job-title-input';
        input.value = job.title;
        input.maxLength = 120;
        titleEl.textContent = '';
        titleEl.appendChild(input);
        input.focus();
        input.select();

        const commit = async () => {
            if (activeJobId !== job.id) return;
            const newTitle = input.value.trim();
            if (newTitle && newTitle !== job.title) {
                try {
                    const response = await window.Jobs.fetchJob(`/api/jobs/${job.id}`, {
                        method: 'PATCH',
                        headers: window.jsonSessionHeaders(),
                        body: JSON.stringify({ title: newTitle }),
                    });
                    await window.requireOk(response);
                    const updated = await response.json();
                    applyJobUpdate(job, updated);
                } catch (error) {
                    if (activeJobId === job.id) showHeaderError(error.message);
                }
            }
            if (activeJobId === job.id && titleEl.contains(input)) titleEl.textContent = getJob(job.id)?.title ?? job.title;
        };

        input.addEventListener('keydown', (e) => {
            if (e.isComposing) return;
            if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
            if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                input.value = job.title;
                titleEl.focus();
            }
        });
        input.addEventListener('blur', commit, { once: true });
    }

    function headerPeople() {
        return getJobRecipientOptions().sort(comparePersonOptions);
    }

    function showHeaderError(message = '') {
        document.getElementById('job-detail-update-error').textContent = message;
    }

    function closeHeaderPicker(restoreFocus = false) {
        return headerPickers.some(picker => picker.close(restoreFocus));
    }

    function renderHeader() {
        const job = getJob(activeJobId);
        if (!job) return;
        window.JobsPanel?.showDetail(job);
        let review = document.getElementById('job-review');
        if (!review) {
            review = document.createElement('button');
            review.id = 'job-review';
            review.type = 'button';
            review.textContent = 'Review';
            (document.getElementById('jobs-detail-tools') || document.querySelector('.jobs-detail-actions')).prepend(review);
        }
        review.hidden = job.workflow?.id !== 'independent_review';
        review.onclick = () => window.Jobs.review(job.id);
        const state = jobStates.find(option => option.value === job.status);
        const dot = document.getElementById('job-detail-status');
        const stateButton = document.getElementById('job-detail-state');
        const title = document.getElementById('jobs-conv-title');
        const channel = document.getElementById('job-detail-channel');
        const assignee = document.getElementById('job-detail-assignee');
        const waiting = document.getElementById('job-waiting-toggle');

        document.getElementById('job-detail-id').textContent = `#${job.id}`;
        if (!title.querySelector('input')) title.textContent = job.title;
        channel.textContent = job.channel ? `#${job.channel}` : '';
        channel.dataset.hint = channel.textContent;
        channel.hidden = !job.channel;
        channel.href = `#${encodeURIComponent(job.channel || '')}`;
        dot.className = `job-status-dot ${state?.value || ''}`;
        dot.dataset.hint = state?.label || 'State';
        stateButton.textContent = state?.label || 'State';
        stateButton.setAttribute('aria-label', state ? `State: ${state.label}` : 'State');
        const stateChanged = stateButton.dataset.state !== state?.value;
        stateButton.dataset.state = state?.value || '';
        stateButton.disabled = !window.SESSION_TOKEN;

        const people = headerPeople();
        const person = people.find(({ name }) => name === job.assignee);
        assignee.textContent = `Assigned To: ${person?.label || job.assignee || '—'}`;
        assignee.disabled = !window.SESSION_TOKEN;
        const wait = waitingSelection(job, people, getJobs());
        waiting.textContent = `Waiting On: ${wait.label}`;
        waiting.dataset.state = wait.warning ? 'warning' : '';
        waiting.disabled = !window.SESSION_TOKEN || !jobIsActive(job);
        waiting.dataset.hint = wait.description || '';
        if (wait.description) waiting.setAttribute('aria-description', wait.description);
        else waiting.removeAttribute('aria-description');

        for (const button of [stateButton, assignee, waiting]) {
            if ((button.disabled || (button === stateButton && stateChanged))
                    && button.getAttribute('aria-expanded') === 'true') {
                closeHeaderPicker();
                document.querySelector('.jobs-back-btn').focus({ preventScroll: true });
            }
        }
    }

    async function updateHeader(body) {
        const job = getJob(activeJobId);
        if (!job || pendingHeaderUpdates.has(job.id)) return false;
        showHeaderError();
        pendingHeaderUpdates.add(job.id);
        try {
            const response = await window.Jobs.fetchJob(`/api/jobs/${job.id}`, {
                method: 'PATCH',
                headers: window.jsonSessionHeaders(),
                body: JSON.stringify(body),
            });
            await window.requireOk(response);
            applyJobUpdate(job, await response.json());
            return true;
        } catch (error) {
            if (activeJobId === job.id) showHeaderError(error.message);
            return false;
        } finally {
            pendingHeaderUpdates.delete(job.id);
        }
    }

    async function toggleJobStatus(status) {
        const job = getJob(activeJobId);
        if (status === 'archived' && status !== job?.status) {
            const allowed = await window.Jobs.canClose(job);
            if (job !== getJob(activeJobId)) return false;
            if (!allowed) {
                showHeaderError('Closing requires independent approval and close permission.');
                return false;
            }
        }
        return status === job?.status ? true : updateHeader({ status });
    }

    function setupHeader() {
        const title = document.getElementById('jobs-conv-title');
        title.onkeydown = event => {
            if (event.target !== title || !['Enter', ' '].includes(event.key)) return;
            event.preventDefault();
            title.click();
        };
        document.getElementById('job-detail-channel').onclick = event => {
            event.preventDefault();
            const channel = getJob(activeJobId)?.channel;
            if (channel) {
                window.switchChannel(channel);
            }
        };

        function addPicker(id, options, select) {
            const button = document.getElementById(id);
            headerPickers.push(createHeaderListbox(button, options, select, () => {
                closeHeaderPicker();
                showHeaderError();
            }));
        }

        addPicker('job-detail-state', () => {
            const selected = getJob(activeJobId)?.status;
            const options = selected === 'archived' && window.SESSION_TOKEN
                ? [...jobStates, { value: 'delete', label: 'Delete' }] : jobStates;
            const workflow = getJob(activeJobId)?.workflow;
            if (selected !== 'archived' && workflow?.id === 'independent_review' && workflow.state !== 'approved') {
                return { options: options.filter(option => option.value !== 'archived'), selected };
            }
            return { options, selected };
        }, option => {
            if (option.value !== 'delete') return toggleJobStatus(option.value);
            closeHeaderPicker();
            document.getElementById('job-detail-state').focus({ preventScroll: true });
            window.deleteJobPermanent(activeJobId);
            return true;
        });
        addPicker('job-detail-assignee', () => ({
            options: headerPeople().map(({ name, label }) => ({ label, value: name })),
            selected: getJob(activeJobId)?.assignee,
        }), option => updateHeader({ assignee: option.value }));
        addPicker('job-waiting-toggle', () => {
            const job = getJob(activeJobId);
            const people = headerPeople();
            for (const target of [window.username, job.waiting_on]) {
                if (target && !people.some(({ name }) => name === target)) people.push({ name: target, label: target });
            }
            const jobs = getJobs();
            return {
                options: waitingOptions(job, people.sort(comparePersonOptions), jobs),
                selected: waitingSelection(job, people, jobs).value,
            };
        }, option => updateHeader(option.body));
    }

    function updateJobReopenAction(job) {
        const eligible = job.lifecycle?.core_id === 'core.closed' && job.lifecycle.close_outcome === 'completed';
        const lastRequest = job.reopen_requests?.at(-1);
        const pending = eligible && lastRequest?.status === 'pending' && lastRequest.job_version === job.lifecycle.version;
        const button = document.getElementById('job-reopen-button');
        button.hidden = !eligible || pending;
        document.getElementById('job-reopen-pending').hidden = !pending;
        if (button.hidden) document.getElementById('job-reopen-form').hidden = true;
    }

    function setupJobReopen() {
        const button = document.getElementById('job-reopen-button');
        const form = document.getElementById('job-reopen-form');
        const reason = form.querySelector('textarea');
        const submit = form.querySelector('[type="submit"]');
        const feedback = form.querySelector('[role="status"]');
        button.addEventListener('click', () => {
            form.reset();
            feedback.textContent = '';
            form.hidden = false;
            reason.focus();
        });
        form.querySelector('[type="button"]').addEventListener('click', () => {
            form.hidden = true;
            button.focus();
        });
        form.addEventListener('submit', async event => {
            event.preventDefault();
            const job = getJob(activeJobId);
            if (!job || submit.disabled || !reason.value.trim()) return;
            submit.disabled = true;
            feedback.textContent = 'Sending reopen request…';
            try {
                const result = await postJobAction(`/api/jobs/${job.id}/reopen-requests`, {
                    job_uid: job.uid, expected_version: job.lifecycle.version, reason: reason.value.trim(),
                });
                const current = getJob(job.id);
                if (current?.lifecycle?.version === result.job.lifecycle.version && !current.reopen_requests?.some(row => row.id === result.request.id)) {
                    current.reopen_requests = result.job.reopen_requests;
                    if (activeJobId === job.id) updateJobReopenAction(current);
                }
                if (activeJobId === job.id) {
                    form.hidden = true;
                    document.getElementById('jobs-conv-title').focus();
                }
                window.showToast?.('Reopen request posted in the Job’s channel.');
            } catch (error) {
                if (activeJobId === job.id) feedback.textContent = error.message;
            } finally {
                submit.disabled = false;
            }
        });
    }

    function handleJobEscape() {
        const view = document.getElementById('jobs-conversation-view');
        if (activeJobId === null || view.closest('.hidden, [hidden], [inert]')) return false;
        if (closeInspector(true) || closeHeaderPicker(true)) return true;
        const reopen = document.getElementById('job-reopen-form');
        if (!reopen.hidden) {
            reopen.querySelector('button[type="button"]').click();
            return true;
        }
        if (thread.cancelDelete()) return true;
        if (clearMessageReply()) {
            document.getElementById('input').focus();
            return true;
        }
        jobsBack();
        return true;
    }

    function showJobsListView() {
        closeInspector();
        clearMessageReply();
        if (activeJobId !== null) stopVoice();
        thread.cancelDelete();
        saveJobDraft();
        scroll.save(activeJobId);
        activeJobId = null;
        onActiveJobChange(null);
        closeHeaderPicker();
        showHeaderError();
        updateJobSend();
        document.getElementById('jobs-conversation-view').classList.add('hidden');
    }

    function jobsBack() {
        if (window.Jobs?.closeMainJob?.()) return;
        const jobId = activeJobId;
        showJobsListView();
        restoreBoardFocus(jobId);
    }

    function isViewingJob(jobId) {
        const conversation = document.getElementById('jobs-conversation-view');
        return activeJobId === jobId && !conversation.closest('.hidden, [hidden], [inert]');
    }

    function receiveJobMessage(data, sender, isSelfMessage) {
        thread.queueUpdate(data.job_id, data.message.id, data.message);
        const viewing = Boolean(isViewingJob(data.job_id) && scroll.current);
        if (!isSelfMessage) {
            const normalized = _normalizeJobRecipient(sender);
            const hasStoredTarget = Object.prototype.hasOwnProperty.call(jobReplyTargets, data.job_id);
            if (normalized && hasStoredTarget && jobReplyTargets[data.job_id] !== null) {
                jobReplyTargets[data.job_id] = normalized;
                if (viewing) updateJobSend();
            }
        }
        return viewing;
    }

    function appendLiveMessage(message) {
        const viewport = document.getElementById('jobs-conv-messages');
        const content = document.getElementById('jobs-conv-message-content');
        const messageId = CSS.escape(String(message.id ?? ''));
        if (message.deleted || content.querySelector('[data-msg-id="' + messageId + '"]')) return;
        scroll.captureInput(viewport);
        content.querySelector(':is(.job-thread-empty, .job-thread-error)')?.remove();
        thread.append(message, content);
        if (viewport.clientHeight) scroll.followLiveMessage(viewport);
    }

    function removeLiveMessage(jobId, messageId) {
        if (activeJobId === jobId && messageReply?.id === messageId) clearMessageReply();
        if (!isViewingJob(jobId)) return;
        const viewport = document.getElementById('jobs-conv-messages');
        thread.remove(viewport.querySelector(`.job-msg[data-msg-id="${messageId}"]`));
        markJobRead(jobId);
    }

    function updateJobRecord(job) {
        if (activeJobId !== job.id) return;
        updateJobReopenAction(job);
        updateJobWatchdogHeader(job);
    }

    function forgetJobScroll(jobId) {
        if (activeJobId === jobId && !window.Jobs?.closeMainJob?.()) showJobsListView();
        scroll.forget(jobId);
    }

    function forgetDeletedJob(jobId) {
        if (jobId === activeJobId) closeInspector();
        forgetJobScroll(jobId);
        jobDrafts.delete(jobId);
        jobDraftMentions.delete(jobId);
        jobAttachmentDrafts.delete(jobId);
    }

    function reconcileJobs(extantIds) {
        if (activeJobId !== null && !extantIds.has(activeJobId)) {
            closeInspector();
            forgetJobScroll(activeJobId);
        }
        scroll.retain(extantIds);
    }

    const replyError = document.createElement('div');
    replyError.setAttribute('role', 'alert');
    replyError.className = 'job-reply-error';

    function renderMessageReply() {
        replyError.textContent = '';
        const reply = messageReply;
        const target = replyPreview.querySelector('.job-message-reply-text');
        replyPreview.hidden = !reply;
        target.replaceChildren();
        if (!reply) return;
        const name = document.createElement('strong');
        name.textContent = reply.sender;
        name.style.color = window.getColor(reply.sender);
        target.append('Replying to ', name, ': ', reply.text);
    }

    function startMessageReply(jobId, message, renderedText) {
        if (activeJobId !== jobId) return;
        const text = (renderedText ?? message.text ?? '').replace(/\s+/g, ' ').trim();
        messageReply = { jobUid: getJob(jobId)?.uid, id: message.id, sender: message.sender, text };
        renderMessageReply();
        window.chatComposer.replies.focusReply(message, message.text ?? '');
    }

    function clearMessageReply() {
        if (!messageReply) return false;
        messageReply = null;
        renderMessageReply();
        return true;
    }

    function init() {
        document.querySelector('.jobs-conv-input').append(replyPreview, replyError);
        replyPreview.querySelector('button').addEventListener('click', () => {
            clearMessageReply();
            document.getElementById('input').focus();
        });
        setupJobsInput();
        setupJobReopen();
        setupHeader();
        scroll.init();
    }

    return {
        init, closeInspector, showJobsListView, openJobConversation, jobsBack, handleJobEscape, stopVoice,
        saveJobScroll: () => scroll.save(activeJobId),
        draftPreview, canSendJob, toggleJobStatus,
        sendJobMessage, uploadJobImage, removeJobAttachment,
        receiveJobMessage, appendLiveMessage, removeLiveMessage,
        updateJobRecord, forgetJobScroll, forgetDeletedJob, reconcileJobs,
        renderHeader,
        queueThreadUpdate: thread.queueUpdate,
        appendJobMessage: thread.append,
        startDeleteJobMessage: thread.startDelete,
        confirmDeleteJobMessage: thread.confirmDelete,
        cancelDeleteJobMessage: thread.cancelDelete,
        acceptSuggestion: thread.acceptSuggestion,
        dismissSuggestion: thread.dismissSuggestion,
    };
}
