import { comparePersonOptions } from '../composer/menus.js';
import { createVoiceInput } from '../composer/voice.js?v=3';
import { createJobScroll } from './scroll.js';
import { createJobThread } from './thread.js?v=1';
import { jobWaitingOnChip } from './presentation.js?v=1';
import { createWaitingPicker } from './waiting.js';

// The shell owns the Job records and list. This controller owns the selected
// Job, conversation, draft state and the transition back to the board.
export function createJobDetail({
    getJob, onActiveJobChange, markJobRead, renderJobsList, restoreBoardFocus,
    getJobRecipientOptions, normalizeRecipient: _normalizeJobRecipient,
    uploadAttachment, createAttachmentPreview, attachmentMarkup,
    updateJobWatchdogHeader, postJobAction, getJobs, applyWaitUpdate,
}) {
    let activeJobId = null; // currently viewing job in conversation view
    const jobReplyTargets = {}; // { job_id: default agent recipient }
    const jobDrafts = new Map();
    const jobDraftMentions = new Map(); // range of the mention inserted by a Job pill
    const jobAttachmentDrafts = new Map();
    let jobOpenRequest = 0;
    let jobUploads = 0;
    let jobMentionVisible = false;
    let jobMentionIndex = 0;
    let jobMentionStart = -1;
    let jobRecipientOffset = null;
    let waitingPicker;
    const voice = createVoiceInput({ inputId: 'jobs-conv-input-text', buttonId: 'job-mic' });
    const stopVoice = () => voice.stopVoice(false);
    const scroll = createJobScroll();
    const thread = createJobThread({ getActiveJobId: () => activeJobId, getJob, scroll, attachmentMarkup });

    function setupJobsInput() {
        const input = document.getElementById('jobs-conv-input-text');
        if (!input) return;
        input.addEventListener('keydown', (e) => {
            if (e.isComposing) return;
            if (e.key === 'Enter' && !e.shiftKey && !jobMentionVisible) {
                e.preventDefault();
                sendJobMessage();
                return;
            }
            if (e.key === 'Tab' && !jobMentionVisible && activeJobId) {
                e.preventDefault();
                cycleJobReplyTarget(e.shiftKey ? -1 : 1);
            }
        });
        const mic = document.getElementById('job-mic');
        mic.addEventListener('mousedown', event => event.preventDefault());
        mic.addEventListener('click', voice.toggleVoice);
        let beforeEdit;
        input.addEventListener('beforeinput', () => { beforeEdit = input.value; });
        input.addEventListener('input', () => {
            trackJobDraftMention(beforeEdit, input.value);
            beforeEdit = undefined;
            voice.restartVoiceAfterEdit();
            resizeJobInput(input);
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
        input.style.height = 'auto';
        input.style.height = Math.min(input.scrollHeight, 120) + 'px';
    }

    function setJobInput(input, text, starter = false) {
        input.value = text;
        input.placeholder = starter ? 'Send to assign · click to edit' : 'Message...';
        input.classList.toggle('job-starter-prefill', starter);
        resizeJobInput(input);
    }

    function saveJobDraft() {
        if (activeJobId === null) return;
        const input = document.getElementById('jobs-conv-input-text');
        if (input.value && !input.classList.contains('job-starter-prefill')) {
            jobDrafts.set(activeJobId, input.value);
        } else {
            jobDrafts.delete(activeJobId);
            jobDraftMentions.delete(activeJobId);
        }
    }

    function _extractJobMentionTargets(text) {
        if (!text) return [];
        const opts = getJobRecipientOptions();
        if (opts.length === 0) return [];
        const byLower = {};
        for (const o of opts) byLower[o.name.toLowerCase()] = o.name;
        const hits = [];
        const re = /@([a-zA-Z][\w-]*)/g;
        let m;
        while ((m = re.exec(text)) !== null) {
            const key = m[1].toLowerCase();
            const canonical = byLower[key];
            if (canonical && !hits.includes(canonical)) hits.push(canonical);
        }
        return hits;
    }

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

    function updateJobReplyTargetUI() {
        const btn = document.getElementById('job-reply-target-btn');
        const dot = document.getElementById('job-reply-target-dot');
        const nameEl = document.getElementById('job-reply-target-name');
        if (!btn || !dot || !nameEl) return;
        const opts = activeJobId ? getJobRecipientOptions() : [];
        if (opts.length === 0) {
            btn.style.removeProperty('--agent-color');
            btn.classList.add('hidden');
            if (jobRecipientOffset !== null) closeJobMentionMenu();
            return;
        }
        const hasStored = Object.prototype.hasOwnProperty.call(jobReplyTargets, activeJobId);
        let selected = null;
        if (hasStored) {
            const stored = jobReplyTargets[activeJobId];
            if (stored !== null) {
                const normalized = _normalizeJobRecipient(stored, opts);
                selected = opts.find(o => o.name === normalized) || null;
            }
        }
        if (!selected && hasStored && jobReplyTargets[activeJobId] !== null) {
            jobReplyTargets[activeJobId] = null;
        }
        if (selected?.color && selected.color !== 'var(--accent)') {
            btn.style.setProperty('--agent-color', selected.color);
        } else {
            btn.style.removeProperty('--agent-color');
        }
        if (selected) {
            nameEl.textContent = selected.label || selected.name;
            btn.title = `Choose reply target (currently ${selected.label || selected.name})`;
        } else {
            nameEl.textContent = 'none';
            btn.title = 'Choose reply target';
        }
        btn.classList.toggle('no-target', !selected);
        btn.classList.remove('hidden');
    }

    function cycleJobReplyTarget(step = 1) {
        if (!activeJobId) return;
        const opts = getJobRecipientOptions();
        if (opts.length === 0) return;
        const current = _normalizeJobRecipient(jobReplyTargets[activeJobId], opts);
        let idx = opts.findIndex(o => o.name === current);
        if (idx < 0) {
            idx = step < 0 ? opts.length - 1 : 0;
        } else {
            idx = (idx + step + opts.length) % opts.length;
        }
        jobReplyTargets[activeJobId] = opts[idx].name;
        updateJobReplyTargetUI();
        document.getElementById('jobs-conv-input-text')?.focus();
    }

    async function openJobConversation(jobId, mentionTarget = '', { focus = true, reveal } = {}) {
        const job = getJob(jobId);
        if (!job) return;
        const request = ++jobOpenRequest;
        stopVoice();
        saveJobDraft();
        scroll.save(activeJobId);
        closeJobMentionMenu();
        waitingPicker?.close();
        activeJobId = jobId;
        onActiveJobChange(jobId);
        waitingPicker?.render();
        markJobRead(jobId);

        const listView = document.getElementById('jobs-list-view');
        const convView = document.getElementById('jobs-conversation-view');
        const jobInput = document.getElementById('jobs-conv-input-text');
        let draft = jobDrafts.get(jobId) ?? '';
        if (mentionTarget) {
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
        }
        setJobInput(jobInput, draft);
        renderJobAttachments();
        // Prepare content while conv view is still hidden
        // Set header — click to edit title inline
        const titleEl = document.getElementById('jobs-conv-title');
        titleEl.textContent = job.title;
        titleEl.onclick = () => startEditJobTitle(job, titleEl);
        updateJobToggles(job.status);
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
        const messages = await thread.load(jobId);
        if (activeJobId !== jobId || request !== jobOpenRequest) return;
        if (reveal) {
            if (!messages || !reveal()) {
                showJobsListView();
                return;
            }
        } else if (document.getElementById('jobs-panel').classList.contains('hidden')) {
            return;
        }
        const target = mentionTarget || resolveJobDefaultRecipient(job, messages ?? []);
        if (target) jobReplyTargets[jobId] = target;
        markJobRead(jobId);
        updateJobReplyTargetUI();

        // Switch views — instant swap (animation deferred to future Motion Guard impl)
        listView.classList.add('hidden');
        convView.classList.remove('hidden');

        // Pre-fill starter text for empty jobs
        const msgCount = (job.messages || []).filter(m => !m?.deleted).length;
        if (!mentionTarget && msgCount === 0 && target && !jobInput.value) {
            setJobInput(jobInput, `@${target} start this job`, true);
        } else {
            resizeJobInput(jobInput);
            if (focus) jobInput.focus({ preventScroll: true });
            if (mentionTarget) jobInput.setSelectionRange(jobInput.value.length, jobInput.value.length);
        }
        const viewport = document.getElementById('jobs-conv-messages');
        scroll.restore(viewport, jobId, Boolean(messages));
        return true;
    }

    async function sendJobMessage() {
        const jobId = activeJobId;
        if (!jobId) return;
        const input = document.getElementById('jobs-conv-input-text');
        const draft = input.value;
        const text = draft.trim();
        const attachments = jobAttachmentDrafts.get(jobId) ?? [];
        if (jobUploads > 0 || (!text && attachments.length === 0)) return;
        closeJobMentionMenu();
        const explicitTargets = _extractJobMentionTargets(text);
        const hasBroadcastMention = /@(?:all|both)\b/i.test(text);
        let outboundText = text;
        if (explicitTargets.length > 0) {
            jobReplyTargets[activeJobId] = explicitTargets[0];
        } else if (!hasBroadcastMention) {
            const target = _normalizeJobRecipient(jobReplyTargets[activeJobId]);
            if (target) {
                outboundText = text ? `@${target} ${text}` : `@${target}`;
            }
        }

        try {
            const resp = await fetch(`/api/jobs/${jobId}/messages`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({
                    text: outboundText,
                    sender: window.username,
                    attachments,
                }),
            });
            await window.requireOk(resp);
            if (resp.ok) {
                const currentDraft = activeJobId === jobId ? input.value : jobDrafts.get(jobId);
                if (currentDraft === draft) {
                    jobDrafts.delete(jobId);
                    jobDraftMentions.delete(jobId);
                    if (activeJobId === jobId) {
                        setJobInput(input, '');
                        voice.restartVoiceAfterEdit();
                    }
                }
                const remaining = jobAttachmentDrafts.get(jobId)?.filter(att => !attachments.includes(att));
                if (remaining?.length) jobAttachmentDrafts.set(jobId, remaining);
                else jobAttachmentDrafts.delete(jobId);
                if (activeJobId === jobId) {
                    renderJobAttachments();
                    updateJobReplyTargetUI();
                }
            }
        } catch (e) {
            window.showActionError('Could not send job message. Your text and attachments are still available.', e);
        }
    }

    async function uploadJobImage(file, jobId = activeJobId) {
        if (!activeJobId) return;
        if (jobId !== activeJobId) return `${file.name}: job changed. Please attach the file again.`;
        const status = document.getElementById('job-attachment-status');
        jobUploads++;
        document.getElementById('job-send').disabled = true;
        status.textContent = `Uploading ${file.name}…`;
        try {
            const data = await uploadAttachment(file);
            if (jobId !== activeJobId) throw new Error('Job changed. Please attach the file again.');
            const attachments = jobAttachmentDrafts.get(jobId) ?? [];
            jobAttachmentDrafts.set(jobId, [...attachments, data]);
            renderJobAttachments();
            status.textContent = '';
        } catch (error) {
            status.textContent = `${file.name}: ${error.message}`;
            return status.textContent;
        } finally {
            jobUploads--;
            document.getElementById('job-send').disabled = jobUploads > 0;
        }
    }

    function renderJobAttachments() {
        const container = document.getElementById('job-attachments');
        if (!container) return;
        container.innerHTML = '';
        (jobAttachmentDrafts.get(activeJobId) ?? []).forEach((att, i) => {
            container.appendChild(createAttachmentPreview(att, () => removeJobAttachment(i)));
        });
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
        if (titleEl.querySelector('input')) return; // already editing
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
                    await fetch(`/api/jobs/${job.id}`, {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                        body: JSON.stringify({ title: newTitle }),
                    });
                    job.title = newTitle;
                } catch (e) { console.error('Failed to update title:', e); }
            }
            titleEl.textContent = job.title;
            titleEl.onclick = () => startEditJobTitle(job, titleEl);
        };

        input.addEventListener('keydown', (e) => {
            if (e.isComposing) return;
            if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
            if (e.key === 'Escape') {
                e.preventDefault();
                input.value = job.title;
                titleEl.focus();
            }
        });
        input.addEventListener('blur', commit, { once: true });
    }

    async function toggleJobStatus(status) {
        if (!activeJobId) return;
        const job = getJob(activeJobId);
        if (!job) return;

        try {
            await fetch(`/api/jobs/${activeJobId}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({ status }),
            });
            // Update local data
            job.status = status;
            if (status === 'archived') {
                jobsBack();
            } else {
                updateJobToggles(status);
                updateJobReopenAction(job);
                waitingPicker?.render();
            }
            renderJobsList();
        } catch (e) {
            console.error('Failed to update job status:', e);
        }
    }

    function updateJobToggles(activeStatus) {
        const toggles = document.querySelectorAll('#jobs-status-toggles .job-toggle');
        toggles.forEach(t => {
            t.classList.toggle('active', t.dataset.status === activeStatus);
        });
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
        if (activeJobId === null || view.closest('.hidden')) return false;
        if (waitingPicker?.close(true)) return true;
        if (jobMentionVisible) {
            const focusId = jobRecipientOffset === null ? 'jobs-conv-input-text' : 'job-reply-target-btn';
            closeJobMentionMenu();
            document.getElementById(focusId).focus();
            return true;
        }
        const reopen = document.getElementById('job-reopen-form');
        if (!reopen.hidden) {
            reopen.querySelector('button[type="button"]').click();
            return true;
        }
        const confirming = view.querySelector('.job-msg-actions.confirming');
        if (confirming) {
            thread.cancelDelete(activeJobId, Number(confirming.closest('.job-msg').dataset.msgId));
            confirming.querySelector('button')?.focus();
            return true;
        }
        jobsBack();
        return true;
    }

    function setupJobMentions() {
        const input = document.getElementById('jobs-conv-input-text');
        const menu = document.getElementById('job-mention-menu');
        const button = document.getElementById('job-reply-target-btn');
        if (!input || !menu || !button) return;

        input.addEventListener('input', updateJobMentionMenu);
        button.addEventListener('click', (e) => {
            if (jobRecipientOffset !== null) {
                closeJobMentionMenu();
                button.focus();
                return;
            }
            const offset = e.detail ? e.clientX - button.getBoundingClientRect().left : 0;
            openJobRecipientMenu(offset);
        });
        button.addEventListener('keydown', (e) => {
            if (e.key !== 'ArrowDown') return;
            e.preventDefault();
            openJobRecipientMenu(0);
        });
        const handlePickerKeys = (e) => {
            if (!jobMentionVisible || e.isComposing) return;
            const items = menu.children;
            if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                e.preventDefault();
                const step = e.key === 'ArrowUp' ? -1 : 1;
                highlightJobMention(menu, (jobMentionIndex + step + items.length) % items.length);
                items[jobMentionIndex]?.scrollIntoView({ block: 'nearest' });
            } else if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                e.preventDefault();
                if (items[jobMentionIndex]) chooseJobMention(items[jobMentionIndex].dataset.name);
            }
        };
        input.addEventListener('keydown', handlePickerKeys);
        menu.addEventListener('keydown', handlePickerKeys);
        document.addEventListener('pointerdown', (e) => {
            if (!jobMentionVisible || menu.contains(e.target) || button.contains(e.target)) return;
            if (jobRecipientOffset === null && input.contains(e.target)) return;
            closeJobMentionMenu();
        });
        window.addEventListener('resize', positionJobRecipientMenu);
    }

    function closeJobMentionMenu() {
        const menu = document.getElementById('job-mention-menu');
        menu.classList.add('hidden');
        menu.removeAttribute('aria-activedescendant');
        document.getElementById('jobs-conv-input-text').removeAttribute('aria-activedescendant');
        document.getElementById('job-reply-target-btn').setAttribute('aria-expanded', 'false');
        jobMentionVisible = false;
        jobRecipientOffset = null;
    }

    function positionJobRecipientMenu() {
        if (jobRecipientOffset === null) return;
        const menu = document.getElementById('job-mention-menu');
        const composer = menu.parentElement.getBoundingClientRect();
        const panel = document.getElementById('jobs-panel').getBoundingClientRect();
        const button = document.getElementById('job-reply-target-btn').getBoundingClientRect();
        const gap = 4;
        const inset = 8;
        const width = Math.min(224, composer.width - 2 * inset);
        const anchor = button.left - composer.left + jobRecipientOffset;
        menu.style.width = `${width}px`;
        menu.style.left = `${Math.max(inset, Math.min(anchor, composer.width - width - inset))}px`;
        menu.style.bottom = `${composer.bottom - button.top + gap}px`;
        menu.style.maxHeight = `${Math.max(0, Math.min(200, button.top - panel.top - gap - inset))}px`;
    }

    function highlightJobMention(menu, index) {
        jobMentionIndex = index;
        Array.from(menu.children).forEach((row, i) => {
            row.classList.toggle('active', i === index);
        });
        const control = jobRecipientOffset === null ? document.getElementById('jobs-conv-input-text') : menu;
        control.setAttribute('aria-activedescendant', menu.children[index].id);
    }

    function openJobRecipientMenu(offset) {
        const options = [...getJobRecipientOptions()].sort(comparePersonOptions);
        if (!activeJobId || options.length === 0) return;
        const selected = _normalizeJobRecipient(jobReplyTargets[activeJobId], options);
        closeJobMentionMenu();
        jobRecipientOffset = offset;
        showJobMentionMenu(options, 0, selected);
        positionJobRecipientMenu();
        document.getElementById('job-reply-target-btn').setAttribute('aria-expanded', 'true');
        document.getElementById('job-mention-menu').focus({ preventScroll: true });
    }

    function updateJobMentionMenu(activeName) {
        const input = document.getElementById('jobs-conv-input-text');
        const text = input.value;
        const cursor = input.selectionStart;

        let atPos = -1;
        for (let i = cursor - 1; i >= 0; i--) {
            if (text[i] === '@') { atPos = i; break; }
            if (!/[\w\-\s]/.test(text[i])) break;
            if (cursor - i > 30) break;
        }

        if (atPos < 0 || (atPos > 0 && /\w/.test(text[atPos - 1]))) {
            closeJobMentionMenu();
            return;
        }

        const query = text.slice(atPos + 1, cursor).toLowerCase();
        jobMentionStart = atPos;

        const candidates = window.getMentionCandidates();
        const matches = candidates.filter(c =>
            c.name.toLowerCase().includes(query) || c.label.toLowerCase().includes(query)
        );

        if (matches.length === 0) {
            closeJobMentionMenu();
            return;
        }

        const activeIndex = matches.findIndex(item => item.name === activeName);
        const index = activeIndex >= 0 ? activeIndex
            : jobRecipientOffset === null ? Math.min(jobMentionIndex, matches.length - 1) : 0;
        if (jobRecipientOffset !== null) closeJobMentionMenu();
        showJobMentionMenu(matches, index);
    }

    function refreshMentionOrder(rosterChanged) {
        if (!jobMentionVisible || !rosterChanged) return;
        const menu = document.getElementById('job-mention-menu');
        const activeName = menu.children[jobMentionIndex]?.dataset.name;
        if (jobRecipientOffset === null) {
            updateJobMentionMenu(activeName);
            return;
        }
        const options = [...getJobRecipientOptions()].sort(comparePersonOptions);
        if (!options.length) {
            closeJobMentionMenu();
            document.getElementById('jobs-conv-input-text').focus({ preventScroll: true });
            return;
        }
        const index = Math.max(0, options.findIndex(item => item.name === activeName));
        showJobMentionMenu(options, index, _normalizeJobRecipient(jobReplyTargets[activeJobId], options));
        positionJobRecipientMenu();
    }

    function showJobMentionMenu(matches, index, selectedRecipient) {
        const menu = document.getElementById('job-mention-menu');
        const isRecipient = jobRecipientOffset !== null;
        menu.classList.toggle('job-recipient-menu', isRecipient);
        menu.setAttribute('aria-label', isRecipient ? 'Reply target' : 'Agents');
        if (!isRecipient) {
            for (const property of ['width', 'left', 'bottom', 'max-height']) menu.style.removeProperty(property);
        }
        menu.replaceChildren();
        matches.forEach((item, i) => {
            const row = document.createElement('div');
            row.id = `job-mention-option-${i}`;
            row.className = 'mention-item';
            row.setAttribute('role', 'option');
            const selected = item.name === selectedRecipient;
            row.setAttribute('aria-selected', String(selected));
            row.dataset.name = item.name;
            const dot = document.createElement('span');
            dot.className = 'mention-dot';
            dot.style.background = item.color || 'var(--accent)';
            const label = document.createElement('span');
            label.className = 'mention-name';
            label.textContent = item.label;
            row.append(dot, label);
            if (selected) {
                const check = document.createElement('span');
                check.className = 'job-recipient-check';
                check.setAttribute('aria-hidden', 'true');
                check.textContent = '✓';
                row.appendChild(check);
            }
            row.addEventListener('mousedown', (e) => e.preventDefault());
            row.addEventListener('click', () => chooseJobMention(item.name));
            row.addEventListener('mouseenter', () => highlightJobMention(menu, [...menu.children].indexOf(row)));
            menu.appendChild(row);
        });

        highlightJobMention(menu, index);
        menu.classList.remove('hidden');
        jobMentionVisible = true;
    }

    function chooseJobMention(name) {
        if (jobRecipientOffset === null) {
            selectJobMention(name);
            return;
        }
        const recipient = _normalizeJobRecipient(name);
        if (activeJobId && recipient) {
            jobReplyTargets[activeJobId] = recipient;
            updateJobReplyTargetUI();
        }
        closeJobMentionMenu();
        document.getElementById('jobs-conv-input-text').focus();
    }

    function selectJobMention(name) {
        const input = document.getElementById('jobs-conv-input-text');
        const text = input.value;
        const cursor = input.selectionStart;
        const before = text.slice(0, jobMentionStart);
        const after = text.slice(cursor);
        const mention = `@${name} `;
        input.value = before + mention + after;
        trackJobDraftMention(text, input.value);
        const newPos = jobMentionStart + mention.length;
        input.setSelectionRange(newPos, newPos);
        input.focus();
        closeJobMentionMenu();
    }

    function showJobsListView() {
        stopVoice();
        saveJobDraft();
        scroll.save(activeJobId);
        activeJobId = null;
        onActiveJobChange(null);
        waitingPicker?.render();
        closeJobMentionMenu();
        updateJobReplyTargetUI();
        document.getElementById('jobs-conversation-view').classList.add('hidden');
        document.getElementById('jobs-list-view').classList.remove('hidden');
    }

    function jobsBack() {
        const jobId = activeJobId;
        showJobsListView();
        restoreBoardFocus(jobId);
    }

    function isViewingJob(jobId) {
        const panel = document.getElementById('jobs-panel');
        const conversation = document.getElementById('jobs-conversation-view');
        return panel && !panel.classList.contains('hidden')
            && conversation && !conversation.classList.contains('hidden')
            && activeJobId === jobId;
    }

    function receiveJobMessage(data, sender, isSelfMessage) {
        thread.queueUpdate(data.job_id, data.message.id, data.message);
        const viewing = Boolean(isViewingJob(data.job_id) && scroll.current);
        if (!isSelfMessage) {
            const normalized = _normalizeJobRecipient(sender);
            const hasStoredTarget = Object.prototype.hasOwnProperty.call(jobReplyTargets, data.job_id);
            if (normalized && hasStoredTarget && jobReplyTargets[data.job_id] !== null) {
                jobReplyTargets[data.job_id] = normalized;
                if (viewing) updateJobReplyTargetUI();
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
        scroll.followLiveMessage(viewport);
    }

    function removeLiveMessage(jobId, messageId) {
        if (!isViewingJob(jobId)) return;
        const viewport = document.getElementById('jobs-conv-messages');
        thread.remove(viewport.querySelector(`.job-msg[data-msg-id="${messageId}"]`));
        markJobRead(jobId);
    }

    function updateJobRecord(job) {
        if (activeJobId !== job.id) return;
        updateJobToggles(job.status);
        updateJobReopenAction(job);
        updateJobWatchdogHeader(job);
    }

    function forgetJobScroll(jobId) {
        if (activeJobId === jobId) showJobsListView();
        scroll.forget(jobId);
    }

    function forgetDeletedJob(jobId) {
        forgetJobScroll(jobId);
        jobDrafts.delete(jobId);
        jobDraftMentions.delete(jobId);
        jobAttachmentDrafts.delete(jobId);
    }

    function reconcileJobs(extantIds) {
        if (activeJobId !== null && !extantIds.has(activeJobId)) forgetJobScroll(activeJobId);
        scroll.retain(extantIds);
    }

    function init() {
        setupJobsInput();
        setupJobMentions();
        setupJobReopen();
        waitingPicker ??= createWaitingPicker({
            getJobs,
            getActiveJob: () => getJob(activeJobId),
            getJobRecipientOptions,
            renderBadge: job => jobWaitingOnChip(job, _normalizeJobRecipient, getJobs()),
            openJobConversation,
            applyUpdate: applyWaitUpdate,
        });
        scroll.init();
    }

    return {
        init, showJobsListView, openJobConversation, jobsBack, handleJobEscape, stopVoice,
        saveJobScroll: () => scroll.save(activeJobId),
        updateJobReplyTargetUI, refreshMentionOrder, cycleJobReplyTarget, toggleJobStatus,
        sendJobMessage, uploadJobImage, removeJobAttachment,
        receiveJobMessage, appendLiveMessage, removeLiveMessage,
        updateJobRecord, forgetJobScroll, forgetDeletedJob, reconcileJobs,
        renderWaiting: () => waitingPicker?.render(),
        queueThreadUpdate: thread.queueUpdate,
        appendJobMessage: thread.append,
        startDeleteJobMessage: thread.startDelete,
        confirmDeleteJobMessage: thread.confirmDelete,
        cancelDeleteJobMessage: thread.cancelDelete,
        acceptSuggestion: thread.acceptSuggestion,
        dismissSuggestion: thread.dismissSuggestion,
    };
}
