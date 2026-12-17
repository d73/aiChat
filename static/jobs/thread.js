function jobMessageRecipient(msg, assignment) {
    let recipient = msg.recipient || msg.assignee;
    if (!recipient && msg.recipient_identity) {
        if (assignment?.assignee_identity_id === msg.recipient_identity) {
            recipient = assignment.assignee_name;
        } else {
            recipient = Object.keys(window.agentConfig || {}).find(name =>
                window.agentConfig[name].identity_id === msg.recipient_identity);
        }
    }

    return recipient;
}

// Own the loaded thread, in-flight live updates and message-level actions.
export function createJobThread({ getActiveJobId, getJob, scroll, attachmentMarkup, startReply }) {
    let pendingJobMessages = null;
    let confirmation = null;
    const pinRequests = new Map();

    async function loadJobMessages(jobId) {
        if (getActiveJobId() !== jobId) return null;
        const container = document.getElementById('jobs-conv-message-content');
        const pending = { jobId, jobUid: getJob(jobId)?.uid, updates: new Map(), pins: new Map() };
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
            for (const [id, state] of pending.pins) {
                const message = messages.get(id);
                if (message && !message.deleted) messages.set(id, { ...message, pin_state: state });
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
    // Job message toolbar

    function getRow(jobId, messageId) {
        if (getActiveJobId() !== jobId) return null;
        const row = document.querySelector('.job-msg[data-msg-id="' + CSS.escape(String(messageId)) + '"]');
        return row?.dataset.jobUid === (getJob(jobId)?.uid || '') ? row : null;
    }

    function paintPin(row, state) {
        row.dataset.pinState = state || '';
        row.classList.toggle('job-msg-pin-todo', state === 'todo');
        row.classList.toggle('job-msg-pin-done', state === 'done');
        window.MessageToolbar.paintPin(row.querySelector('.todo-hint'), state);
    }

    function receivePin({ job_id: jobId, job_uid: jobUid, message_id: messageId, state }) {
        if (getJob(jobId)?.uid !== jobUid) return;
        if (pendingJobMessages?.jobId === jobId && pendingJobMessages.jobUid === jobUid) {
            pendingJobMessages.pins.set(String(messageId), state);
        }
        const row = getRow(jobId, messageId);
        if (row && row.dataset.removing !== '1') paintPin(row, state);
    }

    window.Hub.on('job', ({ action, data }) => {
        if (action !== 'message_pin') return;
        const request = pinRequests.get(data.job_uid + ':' + data.message_id);
        if (request) request.sawEvent = true;
        receivePin(data);
    });

    function canPin(job) {
        return Boolean(job?.uid && window.SESSION_TOKEN && job.lifecycle?.core_id !== 'core.closed'
            && job.status !== 'archived');
    }

    function updatePinAvailability(job) {
        for (const button of document.querySelectorAll('#jobs-conv-message-content .todo-hint')) {
            button.disabled = !canPin(job);
        }
    }

    async function cyclePin(jobId, jobUid, messageId, row) {
        const key = jobUid + ':' + messageId;
        if (pinRequests.has(key)) return;
        const current = row.dataset.pinState;
        const state = current === 'todo' ? 'done' : current === 'done' ? null : 'todo';
        const request = { sawEvent: false };
        pinRequests.set(key, request);
        try {
            const response = await fetch('/api/jobs/' + jobId + '/messages/' + messageId + '/pin', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({ job_uid: jobUid, state }),
            });
            if (!response.ok) throw new Error('HTTP ' + response.status);
            const committed = await response.json();
            if (!request.sawEvent) receivePin(committed);
        } catch {
            window.showToast('Could not update pin.', 'error');
        } finally {
            pinRequests.delete(key);
        }
    }

    function _animateRemoveJobMessage(msgEl) {
        if (!msgEl || msgEl.dataset.removing === '1') {
            if (msgEl) msgEl?.remove?.();
            return;
        }
        msgEl.dataset.removing = '1';
        const selector = '.job-reply-quote[data-parent-id="' + CSS.escape(msgEl.dataset.msgId) + '"]';
        msgEl.parentElement?.querySelectorAll(selector).forEach(quote => quote.replaceWith(unavailableQuote()));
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

    function cancelDeleteJobMessage() {
        const current = confirmation;
        if (!current) return false;
        confirmation = null;
        clearTimeout(current.timer);
        const { actions, controls } = current;
        const focused = controls.contains(document.activeElement);
        controls.remove();
        actions.classList.remove('confirming');
        if (focused) actions.querySelector('.delete-btn').focus({ preventScroll: true });
        return true;
    }

    function startDeleteJobMessage(jobId, messageId) {
        const row = getRow(jobId, messageId);
        const actions = row?.querySelector('.job-msg-actions');
        if (!actions) return;
        cancelDeleteJobMessage();
        const controls = document.createElement('span');
        controls.className = 'job-msg-delete-controls';
        controls.innerHTML = '<span class="job-msg-delete-label">Delete?</span>'
            + '<button type="button" class="job-msg-confirm-yes">Yes</button>'
            + '<button type="button" class="job-msg-confirm-no">No</button>';
        const yes = controls.querySelector('.job-msg-confirm-yes');
        confirmation = { jobId, messageId, row, actions, controls, timer: setTimeout(cancelDeleteJobMessage, 4000) };
        actions.append(controls);
        actions.classList.add('confirming');
        yes.addEventListener('click', () => confirmDeleteJobMessage(jobId, messageId));
        controls.querySelector('.job-msg-confirm-no').addEventListener('click', cancelDeleteJobMessage);
        yes.focus({ preventScroll: true });
    }

    async function confirmDeleteJobMessage(jobId, messageId) {
        const current = confirmation;
        if (current?.jobId !== jobId || current.messageId !== messageId
                || current.row !== getRow(jobId, messageId) || current.sending) return;
        current.sending = true;
        clearTimeout(current.timer);
        try {
            const response = await fetch('/api/jobs/' + jobId + '/messages/' + messageId, {
                method: 'DELETE',
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (!response.ok) throw new Error('HTTP ' + response.status);
            const row = getRow(jobId, messageId);
            if (row?.dataset.jobUid === current.row.dataset.jobUid) _animateRemoveJobMessage(row);
        } catch {
            window.showToast('Could not delete message.', 'error');
        } finally {
            if (confirmation === current) cancelDeleteJobMessage();
        }
    }

    // ---------------------------------------------------------------------------
    // Append job message to conversation
    // ---------------------------------------------------------------------------

    function unavailableQuote() {
        const quote = document.createElement('div');
        quote.className = 'job-reply-unavailable';
        quote.textContent = 'Original message unavailable';
        return quote;
    }

    function replyQuote(jobId, parentId) {
        const parent = getRow(jobId, parentId);
        if (!parent || parent.dataset.removing) return unavailableQuote();
        const quote = document.createElement('button');
        quote.type = 'button';
        quote.className = 'reply-quote job-reply-quote';
        quote.dataset.parentId = String(parentId);
        const sender = document.createElement('span');
        sender.className = 'reply-sender';
        sender.textContent = parent.querySelector('.job-msg-sender').textContent;
        const snippet = parent.querySelector('.job-msg-text')?.textContent || 'Attachment';
        quote.append(sender, ' ', snippet.replace(/\s+/g, ' ').trim().slice(0, 140));
        quote.addEventListener('click', () => {
            if (getRow(jobId, parentId) !== parent || parent.dataset.removing) return;
            parent.scrollIntoView({ block: 'center' });
            parent.tabIndex = -1;
            parent.focus({ preventScroll: true });
        });
        return quote;
    }

    function appendJobMessage(msg, container = document.getElementById('jobs-conv-message-content')) {
        if (!container || msg?.deleted) return;

        const div = document.createElement('div');
        div.className = 'job-msg' + (msg.type === 'suggestion' ? ' job-suggestion' : '');
        div.dataset.msgId = String(msg.id ?? '');
        const msgId = Number(msg.id);
        const canAct = msg.id != null && Number.isSafeInteger(msgId) && msgId >= 0;
        const activeJobId = getActiveJobId();
        const job = getJob(msg.job_id ?? activeJobId);
        div.dataset.jobUid = job?.uid || '';
        div.dataset.rawText = msg.text || '';
        const headers = window.MessageHeaders;
        const { recipients, body } = headers.split(msg.text || '', jobMessageRecipient(msg, job?.assignment));
        const content = window.renderMarkdown(body);
        const headerContent = `
            <span class="job-msg-sender message-header-name message-header-speaker">${window.escapeHtml(msg.sender)}</span>
            ${headers.recipientsMarkup(recipients, window.escapeHtml)}
            ${headers.metadataMarkup(msg, window.escapeHtml, 'job-msg-time')}`;
        if (msg.type === 'suggestion') {
            const resolved = msg.resolved;
            div.innerHTML = `
                <div class="job-msg-header message-header">
                    <span class="suggestion-pill">Suggestion</span>
                    ${headerContent}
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
                <div class="job-msg-header message-header">
                    ${headerContent}
                </div>
                ${content.hasChildNodes() ? '<div class="job-msg-text"></div>' : ''}
                ${attHtml}
            `;
        }
        headers.attach(div.querySelector('.job-msg-header'), msg, recipients);
        if (job?.uid) window.MentionReceipts?.attach(div, msg, job.uid);
        if (Number.isSafeInteger(msg.reply_to) && msg.reply_to >= 0) {
            div.querySelector('.job-msg-header').after(replyQuote(activeJobId, msg.reply_to));
        }
        div.querySelector('.job-msg-text')?.append(content);
        if (canAct) {
            const strip = document.createElement('div');
            strip.className = 'todo-strip';
            div.prepend(strip);
            const actions = document.createElement('div');
            actions.className = 'msg-actions bubble-actions job-msg-actions';
            actions.setAttribute('role', 'group');
            actions.setAttribute('aria-label', 'Message actions');
            actions.innerHTML = window.MessageToolbar.render(msg.pin_state, !canPin(job));
            div.append(actions);
            window.MessageToolbar.bind(actions, {
                copy: () => window.copyMessageContent(div, '.job-msg-text'),
                pin: () => cyclePin(activeJobId, job?.uid, msgId, div),
                reply: () => startReply(activeJobId, msg, div.querySelector('.job-msg-text')?.textContent),
                delete: () => startDeleteJobMessage(activeJobId, msgId),
            });
            paintPin(div, msg.pin_state);
        }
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
        updatePinAvailability,
        startDelete: startDeleteJobMessage,
        confirmDelete: confirmDeleteJobMessage,
        cancelDelete: cancelDeleteJobMessage,
        acceptSuggestion,
        dismissSuggestion,
    };
}
