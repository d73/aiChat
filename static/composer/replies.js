export function createReplies({ renderedSender, senderAppearance, escapeHtml, selectReplyTarget }) {
    let replyingTo = null;

    function startReply(msgId, event) {
        if (event) event.stopPropagation();
        const el = document.querySelector(`.message[data-id="${msgId}"]`);
        if (!el) return;
        const sender = renderedSender(el);
        const text = el.dataset.rawText || el.querySelector('.msg-text')?.textContent || '';
        replyingTo = { id: msgId, sender, text, channel: el.dataset.channel, bound: el.dataset.boundReply === 'true' };
        renderReplyPreview();

        focusReply(sender, text, replyingTo.bound);
    }

    // Both timelines pass the original sender record, never a display label or a
    // document-wide message lookup (Job and channel IDs can overlap).
    function focusReply(sender, text, bound = false) {
        const resolved = senderAppearance(sender).agent;
        // Prefer verified renames. A restart can replace the session behind a handle.
        const handle = sender.sender_kind === 'agent' ? sender.sender.toLowerCase() : null;
        if (!bound) selectReplyTarget(resolved, handle, sender.sender_base,
            sender.sender_kind === 'human' ? text : undefined);

        document.getElementById('input').focus();
    }

    function renderReplyPreview() {
        let container = document.getElementById('reply-preview');
        if (!replyingTo) {
            if (container) container.remove();
            return;
        }
        if (!container) {
            container = document.createElement('div');
            container.id = 'reply-preview';
            const inputRow = document.getElementById('input-row');
            inputRow.parentNode.insertBefore(container, inputRow);
        }
        const truncated = replyingTo.text.length > 100 ? replyingTo.text.slice(0, 100) + '...' : replyingTo.text;
        const { color, name } = senderAppearance(replyingTo.sender);
        container.innerHTML = `<span class="reply-preview-label">replying to</span> <span style="color: ${color}; font-weight: 600">${escapeHtml(name)}</span>: ${escapeHtml(truncated)} <button class="dismiss-btn reply-cancel" onclick="cancelReply()">&times;</button>`;
    }

    function cancelReply() {
        replyingTo = null;
        const el = document.getElementById('reply-preview');
        if (el) el.remove();
    }

    return { get replyingTo() { return replyingTo; }, startReply, focusReply, renderReplyPreview, cancelReply };
}
