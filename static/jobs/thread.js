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
    // Job message toolbar

    function getRow(jobId, messageId) {
        if (getActiveJobId() !== jobId) return null;
        const row = document.querySelector('.job-msg[data-msg-id="' + CSS.escape(String(messageId)) + '"]');
        return row?.dataset.jobUid === (getJob(jobId)?.uid || '') ? row : null;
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
        div.className = 'job-msg message history-message' + (msg.type === 'suggestion' ? ' job-suggestion' : '');
        div.dataset.msgId = String(msg.id ?? '');
        const msgId = Number(msg.id);
        const canAct = msg.id != null && Number.isSafeInteger(msgId) && msgId >= 0;
        const activeJobId = getActiveJobId();
        const job = getJob(msg.job_id ?? activeJobId);
        div.dataset.jobUid = job?.uid || '';
        div.dataset.rawText = msg.text || '';
        div.dataset.sender = msg.sender;
        div.dataset.senderKind = msg.sender_kind || '';
        div.dataset.senderIdentity = msg.sender_identity || '';
        div.dataset.senderBase = msg.sender_base || '';
        const { avatarHtml, rolePillHtml, senderColor, name } = window.bubbleParts(div, msg);
        div.innerHTML = avatarHtml;
        const bubble = document.createElement('div');
        bubble.className = 'chat-bubble';
        bubble.tabIndex = -1;
        bubble.style.setProperty('--bubble-color', senderColor);
        div.append(bubble);
        const headers = window.MessageHeaders;
        const { recipients, body } = headers.split(msg.text || '', jobMessageRecipient(msg, job?.assignment));
        const content = window.renderMarkdown(body);
        const headerContent = `
            <span class="job-msg-sender msg-sender message-header-name message-header-speaker">${window.escapeHtml(name)}</span>
            ${headers.recipientsMarkup(recipients, window.escapeHtml)}
            ${rolePillHtml}${headers.metadataMarkup(msg, window.escapeHtml, 'job-msg-time msg-time')}`;
        if (msg.type === 'suggestion') {
            const resolved = msg.resolved;
            bubble.innerHTML = `
                <div class="job-msg-header bubble-header message-header">
                    <span class="suggestion-pill">Suggestion</span>
                    ${headerContent}
                </div>
                <div class="job-msg-text msg-text"></div>
                <div class="suggestion-actions">${resolved
                    ? `<span class="suggestion-resolved">${window.escapeHtml(resolved)}</span>`
                    : `<button class="suggestion-accept" onclick="acceptSuggestion(${activeJobId}, ${msg.id})">Accept</button><button class="suggestion-dismiss" onclick="dismissSuggestion(${activeJobId}, ${msg.id})">Dismiss</button>`
                }</div>
            `;
        } else {
            let attHtml = '';
            if (msg.attachments && msg.attachments.length > 0) {
                attHtml = '<div class="job-msg-attachments msg-attachments">';
                for (const att of msg.attachments) {
                    attHtml += attachmentMarkup(att);
                }
                attHtml += '</div>';
            }
            bubble.innerHTML = `
                <div class="job-msg-header bubble-header message-header">
                    ${headerContent}
                </div>
                ${content.hasChildNodes() ? '<div class="job-msg-text msg-text"></div>' : ''}
                ${attHtml}
            `;
        }
        headers.attach(div.querySelector('.job-msg-header'), msg, recipients);
        if (job?.uid) window.MentionReceipts?.attach(bubble, msg, job.uid);
        if (Number.isSafeInteger(msg.reply_to) && msg.reply_to >= 0) {
            div.querySelector('.job-msg-header').after(replyQuote(activeJobId, msg.reply_to));
        }
        div.querySelector('.job-msg-text')?.append(content);
        if (canAct) {
            const actions = document.createElement('div');
            actions.className = 'msg-actions bubble-actions job-msg-actions';
            actions.setAttribute('role', 'group');
            actions.setAttribute('aria-label', 'Message actions');
            actions.innerHTML = window.MessageToolbar.render();
            bubble.append(actions);
            window.MessageToolbar.bind(actions, {
                copy: () => window.copyMessageContent(div, '.job-msg-text'),
                reply: () => startReply(activeJobId, msg, div.querySelector('.job-msg-text')?.textContent),
                delete: () => startDeleteJobMessage(activeJobId, msgId),
            });
        }
        window.MentionAlerts?.decorate(div, msg);
        container.appendChild(div);
    }

    async function resolveSuggestion(jobId, msgIndex, resolution) {
        try {
            const response = await fetch(`/api/jobs/${jobId}/messages/${msgIndex}/resolve`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                body: JSON.stringify({ resolution }),
            });
            await window.requireOk(response);
            document.dispatchEvent(new Event('job-suggestion-resolved'));
            if (getActiveJobId() === jobId && scroll.current) await loadJobMessages(jobId);
        } catch (error) {
            window.showActionError('Could not resolve the suggestion.', error);
        }
    }

    const acceptSuggestion = (jobId, index) => resolveSuggestion(jobId, index, 'accepted');
    const dismissSuggestion = (jobId, index) => resolveSuggestion(jobId, index, 'dismissed');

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
