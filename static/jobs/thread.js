export function renderJobMessageText(msg, assignment) {
    let recipient = msg.recipient || msg.assignee;
    if (!recipient && msg.recipient_identity) {
        if (assignment?.assignee_identity_id === msg.recipient_identity) {
            recipient = assignment.assignee_name;
        } else {
            recipient = Object.keys(window.agentConfig || {}).find(name =>
                window.agentConfig[name].identity_id === msg.recipient_identity);
        }
    }

    const text = msg.text || '';
    const content = window.renderMarkdown(text);
    if (!recipient || !/^\w[\w-]*$/.test(recipient)) return content;
    const leadingMention = text.trimStart().match(/^@(\w[\w-]*)/)?.[1];
    if (leadingMention?.toLowerCase() === recipient.toLowerCase()) return content;

    // Insert the prefix after Markdown parsing so block elements keep their structure.
    const prefix = window.renderMarkdown('@' + recipient);
    if (!content.hasChildNodes()) return prefix;
    const first = content.firstChild;
    (first.nodeName === 'P' ? first : content).prepend(prefix, ' ');
    return content;
}

// Own the loaded thread, in-flight live updates and message-level actions.
export function createJobThread({ getActiveJobId, getJob, scroll, attachmentMarkup }) {
    let pendingJobMessages = null;

    async function loadJobMessages(jobId) {
        if (getActiveJobId() !== jobId) return null;
        const container = document.getElementById('jobs-conv-message-content');
        const pending = { jobId, updates: new Map() };
        pendingJobMessages = pending;
        const isCurrent = () => getActiveJobId() === jobId && pendingJobMessages === pending;

        try {
            const resp = await fetch(`/api/jobs/${jobId}/messages`, {
                headers: { 'X-Session-Token': window.SESSION_TOKEN }
            });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const msgs = await resp.json();
            if (!isCurrent()) return null;
            const messages = new Map(msgs.map(msg => [String(msg.id), msg]));
            for (const [id, update] of pending.updates) {
                if (update) messages.set(id, update);
                else messages.delete(id);
            }
            const currentMessages = [...messages.values()];
            const visibleMsgs = currentMessages.filter(msg => !msg?.deleted);
            const viewport = document.getElementById('jobs-conv-messages');
            scroll.captureInput(viewport);
            const position = scroll.current;
            container.replaceChildren();

            if (visibleMsgs.length === 0) {
                // Only show empty state if there's no brief card either
                const convView = document.getElementById('jobs-conversation-view');
                const hasBrief = !!convView.querySelector('.job-brief-card');
                if (!hasBrief) {
                    container.innerHTML = '<div class="jobs-empty job-thread-empty">No messages yet. Start the conversation!</div>';
                }
            }

            // Render all messages in the scrollable area
            for (const msg of visibleMsgs) {
                appendJobMessage(msg, container);
            }

            if (position) scroll.apply(viewport, position);
            return currentMessages;
        } catch (e) {
            if (isCurrent() && !scroll.current) {
                container.innerHTML = '<div class="jobs-empty job-thread-error">Failed to load messages.</div>';
            }
            return null;
        } finally {
            if (pendingJobMessages === pending) pendingJobMessages = null;
        }
    }

    // ---------------------------------------------------------------------------
    // Job message delete
    // ---------------------------------------------------------------------------

    const _jobMsgDeleteTimers = new Map();
    function _clearJobMsgDeleteTimer(jobId, msgId) {
        const key = `${jobId}:${msgId}`;
        const timer = _jobMsgDeleteTimers.get(key);
        if (timer) clearTimeout(timer);
        _jobMsgDeleteTimers.delete(key);
    }

    function _animateRemoveJobMessage(msgEl) {
        if (!msgEl || msgEl.dataset.removing === '1') {
            if (msgEl) msgEl?.remove?.();
            return;
        }
        msgEl.dataset.removing = '1';
        const h = msgEl.offsetHeight || 0;
        msgEl.style.maxHeight = `${h}px`;
        msgEl.style.overflow = 'hidden';
        msgEl.style.willChange = 'max-height, opacity, transform, margin, padding';
        requestAnimationFrame(() => {
            msgEl.classList.add('job-msg-removing');
            msgEl.style.maxHeight = '0px';
        });
        const cleanup = () => {
            msgEl.removeEventListener('transitionend', cleanup);
            msgEl.remove();
        };
        msgEl.addEventListener('transitionend', cleanup);
        setTimeout(cleanup, 240);
    }

    function _renderJobMsgDeleteDefault(actions, jobId, msgId) {
        if (!actions) return;
        actions.classList.remove('confirming');
        actions.innerHTML = `<button class="job-msg-del-btn" onclick="startDeleteJobMessage(${jobId}, ${msgId})">DEL</button>`;
    }

    function startDeleteJobMessage(jobId, msgId, event) {
        event?.preventDefault?.();
        event?.stopPropagation?.();
        const selector = `.job-msg[data-msg-id="${msgId}"]`;
        const msgEl = document.querySelector(selector);
        const actions = msgEl?.querySelector('.job-msg-actions');
        if (!actions) return;

        document.querySelectorAll('.job-msg-actions.confirming').forEach((el) => {
            const parent = el.closest('.job-msg');
            const priorId = Number(parent?.dataset.msgId || NaN);
            if (Number.isFinite(priorId) && priorId !== Number(msgId)) {
                _clearJobMsgDeleteTimer(jobId, priorId);
                _renderJobMsgDeleteDefault(el, jobId, priorId);
            }
        });

        actions.classList.add('confirming');
        actions.innerHTML = `
            <span class="job-msg-delete-label">Delete?</span>
            <button class="job-msg-confirm-yes" onclick="confirmDeleteJobMessage(${jobId}, ${msgId})">Yes</button>
            <button class="job-msg-confirm-no" onclick="cancelDeleteJobMessage(${jobId}, ${msgId})">No</button>
        `;
        _clearJobMsgDeleteTimer(jobId, msgId);
        const key = `${jobId}:${msgId}`;
        _jobMsgDeleteTimers.set(key, setTimeout(() => {
            cancelDeleteJobMessage(jobId, msgId);
        }, 4000));
    }

    async function confirmDeleteJobMessage(jobId, msgId, event) {
        event?.preventDefault?.();
        event?.stopPropagation?.();
        _clearJobMsgDeleteTimer(jobId, msgId);
        try {
            const resp = await fetch(`/api/jobs/${jobId}/messages/${msgId}`, {
                method: 'DELETE',
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (!resp.ok) {
                cancelDeleteJobMessage(jobId, msgId);
                return;
            }
            const msgEl = document.querySelector(`.job-msg[data-msg-id="${msgId}"]`);
            _animateRemoveJobMessage(msgEl);
        } catch (err) {
            console.error('Failed to delete job message:', err);
            cancelDeleteJobMessage(jobId, msgId);
        }
    }

    function cancelDeleteJobMessage(jobId, msgId, event) {
        event?.preventDefault?.();
        event?.stopPropagation?.();
        _clearJobMsgDeleteTimer(jobId, msgId);
        const msgEl = document.querySelector(`.job-msg[data-msg-id="${msgId}"]`);
        const actions = msgEl?.querySelector('.job-msg-actions');
        _renderJobMsgDeleteDefault(actions, jobId, msgId);
    }

    // ---------------------------------------------------------------------------
    // Append job message to conversation
    // ---------------------------------------------------------------------------

    function appendJobMessage(msg, container = document.getElementById('jobs-conv-message-content')) {
        if (!container || msg?.deleted) return;

        const div = document.createElement('div');
        div.className = 'job-msg' + (msg.type === 'suggestion' ? ' job-suggestion' : '');
        div.dataset.msgId = String(msg.id ?? '');
        const senderColor = window.getColor(msg);
        const msgId = Number(msg.id);
        const canDelete = Number.isFinite(msgId);
        const activeJobId = getActiveJobId();
        const job = getJob(msg.job_id ?? activeJobId);
        const content = renderJobMessageText(msg, job?.assignment);
        const deleteActionHtml = canDelete
            ? `<div class="job-msg-actions"><button class="job-msg-del-btn" onclick="startDeleteJobMessage(${activeJobId}, ${msgId})">DEL</button></div>`
            : '';

        if (msg.type === 'suggestion') {
            const resolved = msg.resolved;
            div.innerHTML = `
                <div class="job-msg-header">
                    <span class="suggestion-pill">Suggestion</span>
                    <span class="job-msg-sender" style="color: ${senderColor}">${window.escapeHtml(msg.sender)}</span>
                    <span class="job-msg-time">${msg.time || ''}</span>
                    ${deleteActionHtml}
                </div>
                <div class="job-msg-text"></div>
                <div class="suggestion-actions">${resolved
                    ? `<span class="suggestion-resolved">${window.escapeHtml(resolved)}</span>`
                    : `<button class="suggestion-accept" onclick="acceptSuggestion(${activeJobId}, ${msg.id})">Accept</button><button class="suggestion-dismiss" onclick="dismissSuggestion(${activeJobId}, ${msg.id})">Dismiss</button>`
                }</div>
            `;
        } else {
            let attHtml = '';
            if (msg.attachments && msg.attachments.length > 0) {
                attHtml = '<div class="job-msg-attachments">';
                for (const att of msg.attachments) {
                    attHtml += attachmentMarkup(att);
                }
                attHtml += '</div>';
            }
            div.innerHTML = `
                <div class="job-msg-header">
                    <span class="job-msg-sender" style="color: ${senderColor}">${window.escapeHtml(msg.sender)}</span>
                    <span class="job-msg-time">${msg.time || ''}</span>
                    ${deleteActionHtml}
                </div>
                ${content.hasChildNodes() ? '<div class="job-msg-text"></div>' : ''}
                ${attHtml}
            `;
        }
        div.querySelector('.job-msg-text')?.append(content);
        window.MentionAlerts?.decorate(div, msg);
        container.appendChild(div);
    }

    async function acceptSuggestion(jobId, msgIndex) {
        try {
            await fetch(`/api/jobs/${jobId}/messages/${msgIndex}/resolve`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({ resolution: 'accepted' }),
            });
            // Reload conversation to reflect change
            if (getActiveJobId() === jobId && scroll.current) await loadJobMessages(jobId);
        } catch (e) {
            console.error('Failed to accept suggestion:', e);
        }
    }

    async function dismissSuggestion(jobId, msgIndex) {
        try {
            await fetch(`/api/jobs/${jobId}/messages/${msgIndex}/resolve`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({ resolution: 'dismissed' }),
            });
            if (getActiveJobId() === jobId && scroll.current) await loadJobMessages(jobId);
        } catch (e) {
            console.error('Failed to dismiss suggestion:', e);
        }
    }

    function queueUpdate(jobId, messageId, message) {
        if (pendingJobMessages?.jobId === jobId) {
            pendingJobMessages.updates.set(String(messageId), message);
        }
    }

    return {
        load: loadJobMessages,
        append: appendJobMessage,
        remove: _animateRemoveJobMessage,
        queueUpdate,
        startDelete: startDeleteJobMessage,
        confirmDelete: confirmDeleteJobMessage,
        cancelDelete: cancelDeleteJobMessage,
        acceptSuggestion,
        dismissSuggestion,
    };
}
