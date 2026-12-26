/* Chat timeline. Loaded as a classic script for the existing page startup order. */
window.MessageToolbar = (() => {
    const MESSAGE_ACTION_ICONS = {
        copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M6 15H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/>',
        reply: '<path d="M9 4 4 9l5 5M4 9h8c4 0 6 2 6 6"/>',
        delete: '<path d="M5 6h14M9 3h6M7 6l1 12h8l1-12M10 9v6M14 9v6"/>'
    };
    function messageActionIcon(name) {
        return `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${MESSAGE_ACTION_ICONS[name]}</svg>`;
    }
    function render() {
        const buttons = [
            ['copy', 'bubble-copy', 'Copy message'],
            ['reply', 'reply-btn', 'Reply'],
            ['delete', 'delete-btn', 'Delete message'],
        ];
        return buttons.map(([action, className, label]) =>
            '<button type="button" class="' + className + '" data-message-action="' + action
            + '" data-hint="' + label + '" aria-label="' + label + '">'
            + messageActionIcon(action) + '</button>'
        ).join('');
    }

    function bind(toolbar, handlers) {
        for (const button of toolbar.querySelectorAll('[data-message-action]')) {
            button.addEventListener('click', event => {
                event.stopPropagation();
                handlers[button.dataset.messageAction](event);
            });
        }
    }

    return { render, bind, icon: messageActionIcon };
})();

// Shared display-only projection for channel and Job message headers.
window.MessageHeaders = (() => {
    const sources = new WeakMap();
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    const pixel = canvas.getContext('2d', { willReadFrequently: true });

    function split(text = '', recipient) {
        const recipients = new Map();
        const add = name => {
            const key = name.toLowerCase();
            if (!recipients.has(key)) recipients.set(key, name);
        };
        const mention = /@(\w[\w-]*)(?=$|[\s,:;!?)]|\.(?![\w]))/y;
        let start = text.match(/^ {0,3}/)[0].length;
        let end = 0;
        while (true) {
            mention.lastIndex = start;
            const match = mention.exec(text);
            if (!match) break;
            add(match[1]);
            end = mention.lastIndex;
            start = end + text.slice(end).match(/^[ \t]*,?[ \t]*/)[0].length;
        }
        if (/^\w[\w-]*$/.test(recipient || '')) add(recipient);
        const body = end ? text.slice(end).replace(/^[ \t]*[,:]?[ \t]*(?:\r?\n)?/, '') : text;
        return { recipients: [...recipients.values()], body };
    }

    const colors = new Map();
    function rgba(color) {
        if (!colors.has(color)) {
            if (colors.size >= 256) colors.clear();
            pixel.clearRect(0, 0, 1, 1);
            pixel.fillStyle = 'transparent';
            pixel.fillStyle = color;
            pixel.fillRect(0, 0, 1, 1);
            colors.set(color, pixel.getImageData(0, 0, 1, 1).data);
        }
        return colors.get(color);
    }

    function luminance([r, g, b]) {
        const linear = value => {
            const channel = value / 255;
            return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
        };
        return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
    }

    function surfaceLuminance(header) {
        const layers = [];
        for (let element = header; element && layers.at(-1)?.[3] !== 255; element = element.parentElement) {
            const background = rgba(getComputedStyle(element).backgroundColor);
            if (background[3]) layers.push(background);
        }
        let surface = [255, 255, 255];
        for (const [r, g, b, opacity] of layers.reverse()) {
            const alpha = opacity / 255;
            surface = [r, g, b].map((value, index) => value * alpha + surface[index] * (1 - alpha));
        }
        return luminance(surface);
    }

    function paintColors(headers) {
        const palette = getComputedStyle(document.documentElement);
        const updates = [];
        for (const header of headers) {
            if (!header.isConnected) continue;
            const background = surfaceLuminance(header);
            for (const name of header.querySelectorAll('.message-header-name')) {
                const candidate = window.getColor(sources.get(name));
                const variable = candidate.match(/^var\((--[\w-]+)\)$/)?.[1];
                const foreground = rgba(variable ? palette.getPropertyValue(variable).trim() : candidate);
                const light = luminance(foreground);
                const ratio = (Math.max(background, light) + 0.05) / (Math.min(background, light) + 0.05);
                updates.push([name, foreground[3] === 255 && ratio >= 4.5 ? candidate : 'var(--text)']);
            }
        }
        for (const [name, color] of updates) name.style.color = color;
    }

    function refreshColors() {
        paintColors(document.querySelectorAll('.message-header'));
    }

    // History and Job rows are assembled before they join the document. Read styles before the next paint.
    const pending = new Set();
    function queueColors(header) {
        if (!header || pending.has(header)) return;
        pending.add(header);
        if (pending.size === 1) {
            requestAnimationFrame(() => {
                paintColors(pending);
                pending.clear();
            });
        }
    }

    function recipientsMarkup(recipients, escapeHtml) {
        if (!recipients.length) return '';
        const visible = recipients.slice(0, 2).map(name =>
            `<span class="message-header-name">${escapeHtml(name)}</span>`
        ).join(', ');
        const extra = recipients.length - 2;
        const names = escapeHtml(recipients.join(', '));
        const more = extra > 0 ? `
            <span class="message-header-overflow">
                <span class="message-header-more" tabindex="0" aria-label="and ${extra} more: ${escapeHtml(recipients.slice(2).join(', '))}">+${extra}</span>
                <span class="message-header-tooltip" role="tooltip">To: ${names}</span>
            </span>` : '';
        return `
            <svg class="message-header-arrow" width="15" height="12" viewBox="0 0 16 12" aria-hidden="true" fill="none"
                stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">
                <path d="M2 6h11M8.5 1.5 13 6l-4.5 4.5"/>
            </svg><span class="sr-only">to</span>
            <span class="message-header-recipients">${visible}</span>${more}`;
    }

    function metadataMarkup(msg, escapeHtml, timeClass = 'msg-time') {
        const edited = msg.edited || msg.edited_at ? '<span class="message-header-edited">(edited)</span>' : '';
        const id = Number.isSafeInteger(msg.id) ? `<span class="msg-num">#${msg.id}</span>` : '';
        return `<span class="message-header-meta">
            ${edited}<span class="${timeClass}">${escapeHtml(msg.time || '')}</span>${id}
        </span>`;
    }

    function attach(header, message, recipients) {
        const names = header.querySelectorAll('.message-header-name');
        sources.set(names[0], message);
        recipients.slice(0, 2).forEach((recipient, index) => sources.set(names[index + 1], recipient));
        queueColors(header);
    }

    function refreshHoveredBubble(event) {
        const row = event.target.closest('.message');
        if (row && !row.contains(event.relatedTarget)) queueColors(row.querySelector('.bubble-header.message-header'));
    }

    document.addEventListener('pointerover', refreshHoveredBubble);
    document.addEventListener('pointerout', refreshHoveredBubble);
    new MutationObserver(refreshColors).observe(document.documentElement, {
        attributeFilter: ['data-theme', 'data-mention-alerts'],
    });
    function renderMessage(msg, { name, modelInfo, rolePillHtml, escapeHtml, renderMarkdown, attachmentMarkup,
        recipient, job = false }) {
        const { recipients, body } = split(msg.text || '', recipient);
        const content = renderMarkdown(body, job ? {} : { hashtags: true });
        const model = job ? '' : `<span class="agent-model-info">${escapeHtml(modelInfo || '')}</span>`;
        const headerContent = `
            <span class="${job ? 'job-msg-sender ' : ''}msg-sender message-header-name message-header-speaker">${escapeHtml(name)}</span>${model}
            ${recipientsMarkup(recipients, escapeHtml)}
            ${rolePillHtml}${metadataMarkup(msg, escapeHtml, job ? 'job-msg-time msg-time' : 'msg-time')}`;
        const attachmentsHtml = msg.attachments?.length
            ? `<div class="${job ? 'job-msg-attachments ' : ''}msg-attachments">${msg.attachments.map(att => attachmentMarkup(att)).join('')}</div>`
            : '';
        return { recipients, content, headerContent, attachmentsHtml };
    }

    return { split, recipientsMarkup, metadataMarkup, attach, refreshColors, renderMessage };
})();

function decisionJobClosure(message) {
    const meta = message?.metadata;
    const closed = meta?.closed_by_job;
    if (message?.type === 'decision' && meta?.resolved === true && !meta.chosen &&
        Number.isSafeInteger(closed?.job_id) && closed.job_id > 0 &&
        typeof closed.job_uid === 'string' && closed.job_uid &&
        Object.keys(meta).every(key => ['choices', 'resolved', 'chosen', 'closed_by_job'].includes(key))) {
        return closed;
    }
    return null;
}

window.DecisionMailIndicators = (() => {
    const states = new Map();
    const envelope = '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>';
    const icons = new Map([
        ['emailed', envelope],
        ['resolved_via_email', '<path d="M2 10V3h12v4M2 4l6 4 6-4M2 10h6m2 1 2 2 3-4"/>'],
        ['send_uncertain', '<path d="M9 12.5H3.5A1.5 1.5 0 0 1 2 11V5a1.5 1.5 0 0 1 1.5-1.5h9A1.5 1.5 0 0 1 14 5v1M2.5 5 8 9l3-2.2M13 8v3"/><circle cx="13" cy="13" r=".4"/>'],
        ['attachment_pending', '<path d="M8 12.5H3.5A1.5 1.5 0 0 1 2 11V5a1.5 1.5 0 0 1 1.5-1.5h9A1.5 1.5 0 0 1 14 5v1.5M2.5 5 8 9l2.5-1.8"/><circle cx="11.5" cy="11" r="3.2"/><path d="M11.5 9.3V11h1.4"/>'],
    ]);
    const provenanceLabels = new Map([
        ['decision_emailed', { label: 'Emailed', text: 'Emailed' }],
        ['from_decision_mail', { label: 'Replied via email', text: 'Email' }],
    ]);
    const attachmentReasons = new Map([
        ['unavailable', 'attachment unavailable'],
        ['invalid', 'attachment couldn’t be verified'],
        ['oversized', 'attachments exceed the size limit'],
        ['no_capable_leader', 'no available email sender can attach the files'],
    ]);
    const timeFormat = new Intl.DateTimeFormat(undefined, {
        hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    });
    let liveSinceRequest = null;

    function deliveryLabel(state) {
        if (state.status === 'send_uncertain') return 'Email delivery couldn’t be confirmed. Reply in aiChat.';
        if (state.status === 'attachment_pending') {
            const reason = attachmentReasons.get(state.reason) ?? 'attachment issue';
            return `Email pending: ${reason}. Reply in aiChat.`;
        }
        const resolved = state.status === 'resolved_via_email';
        const timestamp = resolved ? state.resolved_at : state.emailed_at;
        const date = new Date(typeof timestamp === 'number' ? timestamp * 1000 : timestamp);
        const time = timestamp != null && Number.isFinite(date.getTime()) ? ` at ${timeFormat.format(date)}` : '';
        return resolved ? `Resolved via email reply${time}` : `Emailed${time} · Waiting for reply`;
    }

    function render(badge) {
        if (!badge) return;
        const provenance = provenanceLabels.get(badge.dataset.provenance);
        const state = states.get(badge.dataset.decisionMailId);
        const icon = provenance ? envelope : icons.get(state?.status);
        badge.hidden = !icon;
        if (badge.hidden) {
            delete badge.dataset.status;
            badge.removeAttribute('tabindex');
            return;
        }
        const status = provenance ? badge.dataset.provenance : state.status;
        const label = provenance?.label ?? deliveryLabel(state);
        if (badge.dataset.status === status && badge.dataset.hint === label) return;
        badge.dataset.status = status;
        badge.dataset.hint = label;
        badge.setAttribute('aria-label', label);
        if (provenance) badge.tabIndex = 0;
        else badge.removeAttribute('tabindex');
        badge.innerHTML = `<svg viewBox="0 0 16 16" aria-hidden="true">${icon}</svg>${provenance?.text ?? ''}`;
    }

    function update(state) {
        const id = String(state.msg_id ?? '');
        if (!/^\d+$/.test(id)) return;
        liveSinceRequest?.add(id);
        if (icons.has(state.status)) {
            states.set(id, state);
        } else {
            states.delete(id);
        }
        render(document.getElementById(`message-${id}`)?.querySelector('.decision-mail-badge'));
    }

    async function load(sessionToken) {
        const updated = new Set();
        liveSinceRequest = updated;
        try {
            const response = await fetch('/api/decision-mail', { headers: { 'X-Session-Token': sessionToken } });
            if (!response.ok) return;
            const snapshot = await response.json();
            if (liveSinceRequest !== updated || !snapshot || typeof snapshot !== 'object' || Array.isArray(snapshot)) return;
            // A live event received during the fetch takes precedence over that snapshot.
            for (const id of states.keys()) {
                if (!updated.has(id)) states.delete(id);
            }
            for (const [id, state] of Object.entries(snapshot)) {
                if (!updated.has(id) && icons.has(state?.status)) states.set(id, state);
            }
            document.querySelectorAll('.decision-mail-badge').forEach(render);
        } catch {
            // Existing servers may not have a delivery snapshot.
        } finally {
            if (liveSinceRequest === updated) liveSinceRequest = null;
        }
    }

    function attach(header, message) {
        if (!header) return;
        const isDecision = message.type === 'decision';
        const provenance = isDecision
            ? (message.decision_emailed === true ? 'decision_emailed' : '')
            : (message.from_decision_mail === true ? 'from_decision_mail' : '');
        let badge = header.querySelector('.decision-mail-badge');
        if (!isDecision && !provenance) {
            badge?.remove();
            return;
        }
        if (!badge) {
            badge = document.createElement('span');
            badge.className = 'decision-mail-badge';
            badge.setAttribute('role', 'img');
            header.insertBefore(badge, header.querySelector('.message-header-meta'));
        }
        if (isDecision && !decisionJobClosure(message)) badge.dataset.decisionMailId = message.id;
        else delete badge.dataset.decisionMailId;
        badge.dataset.provenance = provenance;
        render(badge);
    }

    return { attach, load, update };
})();

window.createChatTimeline = function createChatTimeline({
    state, senderAppearance, escapeHtml, renderMarkdown, attachmentMarkup,
    resolveBoundJobDecision, resolveDecision, addCodeCopyButtons,
    renderChannelTabs, mentionsUser, playNotificationSound, showToast, getTopVisibleMsgId,
}) {
    let unreadCount = 0;
    function decisionResolutionMarkup(message, closed = decisionJobClosure(message)) {
        if (closed) {
            return `<div class="decision-job-closed"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M5.5 8h5"/></svg><span>Closed because Job #${closed.job_id} closed</span></div>`;
        }
        return `<div class="decision-resolved">You chose: <strong>${escapeHtml(message.metadata.chosen || '')}</strong></div>`;
    }

    function updateDecisionCard(element, message) {
        if (!element) return;
        window.DecisionMailIndicators.attach(element.querySelector('.bubble-header'), message);
        const choices = element.querySelector('.decision-choices');
        if (message.type !== 'decision' || !choices || !message.metadata?.resolved ||
            choices.querySelector('.decision-job-closed')) return;

        const closed = decisionJobClosure(message);
        if (!closed && message.metadata.closed_by_job && !message.metadata.chosen) return;
        const focused = document.activeElement;
        const moveFocus = closed && choices.contains(focused) && focused.matches('.decision-choice');
        choices.innerHTML = decisionResolutionMarkup(message, closed);
        if (moveFocus) {
            choices.firstElementChild.tabIndex = -1;
            choices.firstElementChild.focus();
        }
        if (closed && element.dataset.channel === state.activeChannel) {
            document.getElementById('decision-card-status').textContent =
                `Decision #${message.id} closed because Job #${closed.job_id} closed.`;
        }
    }

    const renderers = new Map([
        ['join', renderPresence],
        ['leave', renderPresence],
        ['summary', renderSummary],
        ['job_proposal', renderJobProposal],
        ['rule_proposal', renderRuleProposal],
    ]);

    let pendingScrollChannel;
    function scheduleLiveScroll(channel) {
        if (!pendingScrollChannel) {
            requestAnimationFrame(() => {
                const target = pendingScrollChannel;
                pendingScrollChannel = null;
                if (target === state.activeChannel && state.autoScroll && !state.historyLoading) scrollToBottom();
            });
        }
        pendingScrollChannel = channel;
    }

    function appendMessage(msg, options = {}) {
        // History replay and a live delivery can contain the same saved message.
        if (document.getElementById(`message-${msg.id}`)) return;
        // History is noted too, so channel attention survives a reload (see channel-attention.js).
        if (window.ChannelAttention) window.ChannelAttention.noteMessage(msg, { history: !!options.history });
        const container = options.container || document.getElementById('messages');

        // Insert date divider if needed
        if (!options.skipDateDivider) maybeInsertDateDivider(container, msg);

        const el = document.createElement('div');
        el.className = options.history ? 'message history-message' : 'message';
        el.id = `message-${msg.id}`;
        el.dataset.id = msg.id;
        el.dataset.sender = msg.sender;
        el.dataset.senderKind = msg.sender_kind || '';
        el.dataset.senderIdentity = msg.sender_identity || '';
        el.dataset.senderBase = msg.sender_base || '';
        const appearance = senderAppearance(msg);
        const msgChannel = msg.channel || 'general';
        const systemRow = msgChannel === 'system';
        el.dataset.channel = msgChannel;
        if (msg.metadata?.job_reopen) el.dataset.boundReply = 'true';
        if (window.noteChannelActivity) window.noteChannelActivity(msgChannel, msg.timestamp);

        const renderer = renderers.get(msg.type);
        if (systemRow) {
            updateSystemRow(el, msg);
        } else if (renderer) {
            renderer(el, msg, appearance);
        } else if (window._messageRenderers && window._messageRenderers[msg.type]) {
            window._messageRenderers[msg.type](el, msg);
        } else if (msg.type === 'system' || (msg.sender === 'system' && msg.type !== 'decision')) {
            renderSystem(el, msg);
        } else {
            renderChat(el, msg, appearance);
        }

        if (!systemRow) window.appendJobWatchdogAlert?.(el, msg);

        // Hide messages from other channels
        if (msgChannel !== state.activeChannel) {
            el.style.display = 'none';
            // Track unread for background channels (skip joins/leaves and initial history load)
            if (!options.history && state.soundEnabled && msg.type !== 'join' && msg.type !== 'leave') {
                state.channelUnread[msgChannel] = (state.channelUnread[msgChannel] || 0) + 1;
                renderChannelTabs();
                // A mention of you in another channel plays the normal mention sound, even while this page is focused
                if (!systemRow && document.hasFocus() && msg.type === 'chat' && msg.sender && msg.sender.toLowerCase() !== state.username.toLowerCase() && mentionsUser(msg.text)) {
                    playNotificationSound(msg.sender);
                }
            }
        }

        container.appendChild(el);
        if (systemRow && !options.history) {
            window.SystemChannel.appendRegistration(el, msgChannel === state.activeChannel);
            if (msgChannel === state.activeChannel) window.SystemChannel.applyFilter();
        }

        // Collapse consecutive job_created messages into a group
        if (!systemRow && !options.history && msg.type === 'job_created' && window._collapseJobBreadcrumbs) {
            window._collapseJobBreadcrumbs(container, el);
        }

        if (options.history || el.hidden || el.closest('.system-registration-group')?.hidden
            || msgChannel !== state.activeChannel) return;

        // A smooth scroll started by Send can still be moving when the echo arrives.
        // Measure after insertion so wrapped lines are included in the destination.
        if (msg.type === 'chat' && el.classList.contains('self')) {
            state.autoScroll = true;
            scrollToBottom(true);
        } else if (state.autoScroll) {
            scheduleLiveScroll(msgChannel);
        } else {
            unreadCount++;
            updateScrollAnchor();
        }
    }

    function updateSystemRow(el, message) {
        window.SystemChannel.renderRow(el, message, renderMarkdown, attachmentMarkup);
    }

    function renderPresence(el, msg, appearance) {
        el.classList.add('join-msg');
        const color = appearance.color;
        el.innerHTML = `<span class="join-dot" style="background: ${color}"></span><span class="join-text"><strong style="color: ${color}">${escapeHtml(appearance.name)}</strong> ${msg.type === 'join' ? 'joined' : 'left'}</span>`;
    }

    function renderSummary(el, msg, appearance) {
        el.classList.add('summary-msg');
        const color = appearance.color;
        el.innerHTML = `<div class="summary-card"><span class="summary-pill">Summary</span><span class="summary-author" style="color: ${color}">${escapeHtml(appearance.name)}</span><div class="summary-text">${escapeHtml(msg.text)}</div></div>`;
    }

    function renderJobProposal(el, msg, appearance) {
        el.classList.add('proposal-msg');
        const meta = msg.metadata || {};
        const title = escapeHtml(meta.title || '');
        const color = appearance.color;
        const status = meta.status || 'pending';
        const hasJobLink = status === 'accepted' && Number.isSafeInteger(meta.job_id) && meta.job_id > 0;
        el.innerHTML = `
            <div class="proposal-card ${status === 'dismissed' ? 'proposal-resolved' : ''}">
                <div class="proposal-header">
                    <span class="proposal-pill">Job Proposal</span>
                    <span class="proposal-author" style="color: ${color}">${escapeHtml(appearance.name)}</span>
                </div>
                <div class="proposal-title">${title}</div>
                ${meta.body ? '<div class="proposal-body"></div>' : ''}
                ${status === 'accepted' ? '<div class="proposal-status-resolved">Accepted</div>' : ''}
                ${status === 'dismissed' ? '<div class="proposal-status-resolved">Dismissed</div>' : ''}
            </div>
            <div class="msg-actions"><button class="reply-btn" onclick="startReply(${msg.id}, event)" data-hint="Reply" aria-label="Reply">${window.MessageToolbar.icon('reply')}</button><button class="delete-btn" onclick="deleteClick(${msg.id}, event)" data-hint="Delete" aria-label="Delete">${window.MessageToolbar.icon('delete')}</button></div>`;
        if (hasJobLink) {
            const link = document.createElement('a');
            link.href = `/?job=${meta.job_id}`;
            link.textContent = `Job #${meta.job_id}`;
            link.addEventListener('click', event => {
                if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                void window.openJobFromBreadcrumb(meta.job_id);
            });
            el.querySelector('.proposal-status-resolved').append(' · ', link);
        }
        if (meta.body) el.querySelector('.proposal-body').append(renderMarkdown(meta.body));
    }

    function renderRuleProposal(el, msg, appearance) {
        el.classList.add('proposal-msg');
        const meta = msg.metadata || {};
        const ruleText = escapeHtml(meta.text || msg.text || '');
        const color = appearance.color;
        const status = meta.status || 'pending';
        const isPending = status === 'pending';
        el.innerHTML = `
            <div class="proposal-card rule-proposal-card ${isPending ? '' : 'proposal-resolved'}">
                <div class="proposal-header">
                    <span class="proposal-pill rule-proposal-pill">Rule Proposal</span>
                    <span class="proposal-author" style="color: ${color}">${escapeHtml(msg.sender)}</span>
                </div>
                <div class="rule-proposal-text">${ruleText}</div>
                ${isPending ? `
                    <div class="proposal-actions">
                        <button class="proposal-accept" onclick="resolveRuleProposal(${msg.id}, 'activate')">Activate</button>
                        <button class="proposal-request-changes" onclick="resolveRuleProposal(${msg.id}, 'draft')">Add to drafts</button>
                        <button class="proposal-dismiss" onclick="dismissRuleProposal(${msg.id})">Dismiss</button>
                    </div>
                ` : `
                    <div class="proposal-status-resolved">${status === 'activated' ? 'Activated' : status === 'drafted' ? 'Added to drafts' : 'Dismissed'}</div>
                `}
            </div>
            ${!isPending ? `<div class="msg-actions"><button class="reply-btn" onclick="startReply(${msg.id}, event)" data-hint="Reply" aria-label="Reply">${window.MessageToolbar.icon('reply')}</button><button class="delete-btn" onclick="deleteClick(${msg.id}, event)" data-hint="Delete" aria-label="Delete">${window.MessageToolbar.icon('delete')}</button></div>` : ''}`;
    }

    function renderSystem(el, msg) {
        el.classList.add('system-msg');
        if (msg.metadata?.agent_status === true) {
            const card = document.createElement('div');
            card.className = 'status-snapshot';
            card.innerHTML = '<div class="status-snapshot-heading"><strong>aiChat</strong> <span>System</span></div>';
            const request = document.getElementById(`message-${msg.reply_to}`);
            if (request) {
                const quote = document.createElement('button');
                quote.type = 'button';
                quote.className = 'reply-quote';
                quote.dataset.hint = 'Jump to status request';
                quote.textContent = request.dataset.rawText || 'Status request';
                quote.addEventListener('click', () => scrollToMessage(msg.reply_to));
                card.appendChild(quote);
            }
            const text = document.createElement('div');
            text.className = 'msg-text';
            text.textContent = msg.text;
            card.appendChild(text);
            el.appendChild(card);
            return;
        }
        el.innerHTML = `<span class="msg-text">${escapeHtml(msg.text)}</span>`;
    }

    function bubbleParts(el, msg, appearance = senderAppearance(msg)) {
        const isSelf = msg.sender_kind !== 'agent' && !msg.sender_identity
            && msg.sender.toLowerCase() === state.username.toLowerCase();
        const senderColor = appearance.color;
        el.classList.add(isSelf ? 'self' : 'other');

        const agentKey = appearance.agent || '';
        const hatSvg = agentKey && state.agentHats[agentKey];
        const hatHtml = hatSvg ? `<div class="hat-overlay" data-agent="${escapeHtml(agentKey)}">${hatSvg}</div>` : '';
        const avatarHtml = `<div class="avatar-wrap" data-agent="${escapeHtml(agentKey)}"><div class="avatar" style="background-color: ${senderColor}">${appearance.avatar}</div>${hatHtml}</div>`;

        const senderRole = state.agentRoles[appearance.name] || '';
        const roleClass = senderRole ? 'bubble-role has-role' : 'bubble-role';
        const roleLabel = escapeHtml(senderRole || 'choose a role');
        const roleTitle = escapeHtml(senderRole || 'Set role').replaceAll('"', '&quot;');
        const rolePillHtml = !isSelf ? `<button class="${roleClass}" onclick="showBubbleRolePicker(this)" data-hint="${roleTitle}">${roleLabel}</button>` : '';
        return { avatarHtml: isSelf ? '' : avatarHtml, rolePillHtml, senderColor, name: appearance.name };
    }

    function renderChat(el, msg, appearance) {
        const isError = msg.text.startsWith('[') && msg.text.includes('error');
        if (isError) el.classList.add('error-msg');

        const { avatarHtml, rolePillHtml, senderColor } = bubbleParts(el, msg, appearance);

        const { recipients, content, headerContent, attachmentsHtml } = window.MessageHeaders.renderMessage(msg, {
            name: appearance.name, modelInfo: appearance.modelInfo, rolePillHtml, escapeHtml, renderMarkdown, attachmentMarkup,
        });

        const todoStatus = state.todos[msg.id] || null;

        // Reply quote (if this message is a reply)
        let replyHtml = '';
        if (msg.reply_to !== undefined && msg.reply_to !== null) {
            const parentEl = document.querySelector(`.message[data-id="${msg.reply_to}"]`);
            if (parentEl) {
                const parentSender = parentEl.querySelector('.msg-sender')?.textContent || '?';
                const parentText = parentEl.dataset.rawText || parentEl.querySelector('.msg-text')?.textContent || '';
                const truncated = parentText.length > 80 ? parentText.slice(0, 80) + '...' : parentText;
                const parentColor = parentEl.querySelector('.msg-sender')?.style.color || 'var(--text-dim)';
                replyHtml = `<div class="reply-quote" onclick="scrollToMessage(${msg.reply_to})"><span class="reply-sender" style="color: ${parentColor}">${escapeHtml(parentSender)}</span> ${escapeHtml(truncated)}</div>`;
            }
        }

        el.dataset.rawText = msg.text;
        // Inline decision choices (if present)
        let choicesHtml = '';
        const meta = msg.metadata || {};
        const ordinaryDecision = Object.keys(meta).every(key => ['choices', 'resolved', 'chosen'].includes(key));
        const choicesList = meta.job_reopen || ordinaryDecision ? meta.choices || [] : [];
        const closed = decisionJobClosure(msg);
        if (msg.type === 'decision' && (closed || choicesList.length > 0)) {
            if (meta.resolved) {
                choicesHtml = `<div class="decision-choices">${decisionResolutionMarkup(msg, closed)}</div>`;
            } else {
                choicesHtml = '<div class="decision-choices">' + choicesList.map((choice, index) =>
                    `<button type="button" class="decision-choice" data-choice-index="${index}">${escapeHtml(choice)}</button>`
                ).join('') + '</div>';
            }
        }
        el.innerHTML = `
            <div class="todo-strip"></div>${avatarHtml}
            <div class="chat-bubble" style="--bubble-color: ${senderColor}" tabindex="-1">
                ${replyHtml}
                <div class="bubble-header message-header">
                    ${headerContent}
                </div>
                <div class="msg-text"></div>${choicesHtml}${attachmentsHtml}
                <div class="msg-actions bubble-actions" role="group" aria-label="Message actions">
                    ${window.MessageToolbar.render()}
                </div>
            </div>`;
        window.MessageToolbar.bind(el.querySelector('.bubble-actions'), {
            copy: event => window.copyMessage(msg.id, event),
            reply: event => window.startReply(msg.id, event),
            delete: event => window.deleteClick(msg.id, event),
        });
        const header = el.querySelector('.bubble-header');
        window.MessageHeaders.attach(header, msg, recipients);
        if (msg.type === 'decision' || msg.from_decision_mail === true) {
            window.DecisionMailIndicators.attach(header, msg);
        }
        el.querySelector('.msg-text').append(content);
        window.MentionReceipts?.attach(el.querySelector('.chat-bubble'), msg);
        window.MentionAlerts?.decorate(el.querySelector('.chat-bubble'), msg);
        if (todoStatus) el.classList.add('msg-todo', `msg-todo-${todoStatus}`);
        if (msg.metadata?.session_output) el.classList.add('session-output');

        if (choicesHtml && !meta.resolved) {
            el.querySelectorAll('[data-choice-index]').forEach(button => {
                const choice = choicesList[Number(button.dataset.choiceIndex)];
                button.addEventListener('click', () => {
                    if (meta.job_reopen) {
                        resolveBoundJobDecision(msg, choice, button);
                    } else {
                        resolveDecision(msg.id, choice);
                    }
                });
            });
        }
        // Add copy buttons to code blocks
        addCodeCopyButtons(el);
    }

    function getMessageDate(msg) {
        // msg.time is "HH:MM:SS" — we also need the date
        // Use msg.timestamp (epoch) if available, otherwise try to infer from today
        if (msg.timestamp) {
            return new Date(msg.timestamp * 1000).toDateString();
        }
        // Fallback: assume today (messages from history might not have timestamps)
        return new Date().toDateString();
    }

    function formatDateDivider(dateStr) {
        const date = new Date(dateStr);
        const today = new Date();
        const yesterday = new Date(today);
        yesterday.setDate(yesterday.getDate() - 1);

        if (date.toDateString() === today.toDateString()) return 'Today';
        if (date.toDateString() === yesterday.toDateString()) return 'Yesterday';

        return date.toLocaleDateString('en-GB', {
            weekday: 'long', day: 'numeric', month: 'long', year: 'numeric'
        });
    }

    function maybeInsertDateDivider(container, msg) {
        const msgDate = getMessageDate(msg);
        const channel = msg.channel || 'general';
        const lastDate = state.lastMessageDates[channel];

        if (msgDate !== lastDate) {
            state.lastMessageDates[channel] = msgDate;
            const divider = document.createElement('div');
            divider.className = 'date-divider';
            divider.dataset.channel = channel;
            divider.dataset.date = msgDate;
            divider.innerHTML = `<span>${formatDateDivider(msgDate)}</span>`;
            if (channel !== state.activeChannel) {
                divider.style.display = 'none';
            }
            container.appendChild(divider);
        }
    }

    // --- Floating day indicator ---

    let dayFloatDividers = null;   // live HTMLCollection — follows divider add/remove
    let dayFloatFadeTimer = null;
    let dayFloatRafPending = false;

    function dayFloatLabel() {
        if (!dayFloatDividers) {
            const container = document.getElementById('messages');
            if (!container) return null;
            dayFloatDividers = container.getElementsByClassName('date-divider');
        }
        const scroll = document.getElementById('timeline');
        if (!scroll) return null;
        const top = scroll.getBoundingClientRect().top;
        let label = null;
        for (const d of dayFloatDividers) {
            if (d.hidden || d.style.display === 'none') continue;
            if (d.getBoundingClientRect().top <= top) {
                label = d.textContent;
            } else {
                break;
            }
        }
        return label;
    }

    function dayFloatHide() {
        const float = document.getElementById('day-float');
        if (!float) return;
        if (dayFloatFadeTimer) { clearTimeout(dayFloatFadeTimer); dayFloatFadeTimer = null; }
        float.classList.remove('visible');
    }

    function dayFloatOnScroll() {
        if (dayFloatRafPending) return;
        dayFloatRafPending = true;
        requestAnimationFrame(() => {
            dayFloatRafPending = false;
            const float = document.getElementById('day-float');
            if (!float) return;
            const label = dayFloatLabel();
            if (!label) { dayFloatHide(); return; }
            float.querySelector('span').textContent = label;
            float.classList.add('visible');
            if (dayFloatFadeTimer) clearTimeout(dayFloatFadeTimer);
            dayFloatFadeTimer = setTimeout(() => {
                dayFloatFadeTimer = null;
                float.classList.remove('visible');
            }, 1200);
        });
    }

    function dayFloatRefresh() {
        // Recompute without starting the show/fade cycle: swap the label if the
        // pill is relevant, hide (cancelling any fade) if no day is above the top.
        const float = document.getElementById('day-float');
        if (!float) return;
        const label = dayFloatLabel();
        if (!label) { dayFloatHide(); return; }
        float.querySelector('span').textContent = label;
    }

    function scrollToBottom(instant = false) {
        const timeline = document.getElementById('timeline');
        timeline.scrollTo({ top: timeline.scrollHeight, behavior: instant ? 'instant' : 'auto' });
        unreadCount = 0;
        updateScrollAnchor();
    }

    function updateScrollAnchor() {
        const anchor = document.getElementById('scroll-anchor');
        // Only offer the down arrow when more than one screenful of content is below the viewport.
        const tl = document.getElementById('timeline');
        const moreThanScreenBelow = tl && tl.clientHeight > 0 && (tl.scrollHeight - tl.scrollTop - tl.clientHeight) > tl.clientHeight;
        if (state.autoScroll || !moreThanScreenBelow) {
            if (document.activeElement === anchor) tl.focus({ preventScroll: true });
            anchor.classList.add('hidden');
            anchor.style.setProperty('display', 'none', 'important');
        } else {
            anchor.style.removeProperty('display');
            anchor.classList.remove('hidden');
            const badge = anchor.querySelector('.unread-badge');
            if (badge) {
                badge.textContent = unreadCount;
                badge.style.display = unreadCount > 0 ? 'flex' : 'none';
            }
        }
        const status = document.getElementById('unread-message-status');
        const announcement = unreadCount === 0 ? '' :
            unreadCount === 1 ? '1 unread message' : `${unreadCount} unread messages`;
        if (status.textContent !== announcement) status.textContent = announcement;
        repositionScrollAnchor();
    }

    function repositionScrollAnchor() {
        const anchor = document.getElementById('scroll-anchor');
        if (!anchor) return;
        const footer = document.querySelector('footer');
        if (footer) {
            anchor.style.bottom = (footer.offsetHeight + 12) + 'px';
        }
        const timeline = document.getElementById('timeline');
        if (timeline) {
            const rect = timeline.getBoundingClientRect();
            anchor.style.left = (rect.left + rect.width / 2) + 'px';
        }
    }

    function setupScroll() {
        const timeline = document.getElementById('timeline');
        const messages = document.getElementById('messages');

        timeline.addEventListener('wheel', (event) => {
            if (event.deltaY < 0) state.autoScroll = false;
        }, { passive: true });

        timeline.addEventListener('scroll', () => {
            const distFromBottom = timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight;
            state.autoScroll = distFromBottom < 60;

            if (state.autoScroll) {
                unreadCount = 0;
            }
            updateScrollAnchor();
            dayFloatOnScroll();
        });

        // Keep pinned to bottom when content changes (e.g. images load)
        const resizeObserver = new ResizeObserver(() => {
            if (state.autoScroll && !state.historyLoading) {
                scrollToBottom();
            } else {
                updateScrollAnchor();  // content grew/shrank while scrolled up: re-check the one-screen threshold
            }
        });
        resizeObserver.observe(messages);
        resizeObserver.observe(timeline);  // viewport height changes also move the one-screen threshold

        // Reposition scroll-anchor when window resizes or sidebars toggle
        window.addEventListener('resize', repositionScrollAnchor);
        const contentArea = document.querySelector('.content-area');
        if (contentArea) {
            new ResizeObserver(repositionScrollAnchor).observe(contentArea);
        }

        // Support button label collapses via CSS overflow (grid column shrinks naturally).
        // No JS measurement needed.
    }

    function scrollToMessage(msgId, { instant = false } = {}) {
        const el = document.querySelector(`.message[data-id="${msgId}"]`);
        if (!el) {
            if (typeof showToast === 'function') {
                showToast('Message is outside loaded history', 'info');
            }
            return;
        }
        window.SystemChannel?.revealRow(el);
        el.scrollIntoView({ behavior: instant ? 'instant' : 'smooth', block: 'center' });
        el.classList.add('highlight');
        setTimeout(() => el.classList.remove('highlight'), 1500);
    }

    async function _preserveScroll(fn) {
        const timeline = document.getElementById('timeline');
        if (!timeline) { await fn(); return; }

        // Check if we are at the bottom (with a small buffer)
        const wasAtBottom = state.autoScroll || (timeline.scrollHeight - timeline.scrollTop - timeline.clientHeight < 60);
        const topId = getTopVisibleMsgId();

        // Save the exact pixel offset of the top visible message
        let savedOffset = 0;
        if (topId) {
            const el = document.querySelector(`.message[data-id="${topId}"]`);
            if (el) {
                savedOffset = window.SystemChannel.visibleRow(el).getBoundingClientRect().top - timeline.getBoundingClientRect().top;
            }
        }

        // Disable smooth scrolling for instant correction
        const oldSmooth = timeline.style.scrollBehavior;
        timeline.style.scrollBehavior = 'auto';

        await fn();

        // Continuously correct scroll during sidebar CSS transition
        function correctScroll() {
            if (wasAtBottom) {
                timeline.scrollTop = timeline.scrollHeight;
            } else if (topId) {
                const el = document.querySelector(`.message[data-id="${topId}"]`);
                if (el) {
                    const newRect = window.SystemChannel.visibleRow(el).getBoundingClientRect();
                    const timelineRect = timeline.getBoundingClientRect();
                    timeline.scrollTop += (newRect.top - timelineRect.top) - savedOffset;
                }
            }
        }

        // Correct immediately
        void timeline.scrollHeight;
        correctScroll();

        // Keep correcting each frame during the transition (~300ms)
        let frames = 0;
        function tick() {
            correctScroll();
            if (++frames < 20) requestAnimationFrame(tick); // ~333ms at 60fps
            else timeline.style.scrollBehavior = oldSmooth;
        }
        requestAnimationFrame(tick);
    }

    return { bubbleParts, appendMessage, updateSystemRow, updateDecisionCard, dayFloatRefresh, setupScroll, scrollToBottom, updateScrollAnchor,
        repositionScrollAnchor, scrollToMessage, preserveScroll: _preserveScroll };
};
