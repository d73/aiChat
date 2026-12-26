import { createMenus, SLASH_COMMANDS } from './menus.js?v=10';
import { createMentions } from './mentions.js?v=8';
import { createReplies } from './replies.js?v=3';
import { createUploads } from './uploads.js?v=7';
import { createVoiceInput } from './voice.js?v=4';

// The existing classic chat script creates the controller before its DOM-ready setup.
export function createChatComposer({ state, escapeHtml, orderedAgentEntries, updateSchedulePopoverState,
    renderedSender, senderAppearance, uploadFiles, uploadAttachment, createAttachmentPreview,
    repositionScrollAnchor, scrollToBottom }) {
    const voice = createVoiceInput({ inputId: 'input', buttonId: 'mic' });
    const mentions = createMentions({ state, orderedAgentEntries, updateSendButton });
    const replies = createReplies({ renderedSender, senderAppearance, escapeHtml, selectReplyTarget: mentions.selectReplyTarget });
    const menus = createMenus({ state, orderedAgentEntries, escapeHtml, restartVoiceAfterEdit: voice.restartVoiceAfterEdit,
        sendMessage });
    const uploads = createUploads({ state, uploadFiles, uploadAttachment, createAttachmentPreview, repositionScrollAnchor, updateSendButton });

    function setupInput() {
        const input = document.getElementById('input');

        input.addEventListener('keydown', (e) => {
            if (e.isComposing || e.keyCode === 229) return;
            if (e.key === 'Escape' && input.value && !e.defaultPrevented && !e.repeat) {
                e.preventDefault();
                e.stopPropagation();
                voice.stopVoice(false);
                input.value = '';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                return;
            }
            if (e.key !== 'Enter') {
                menus.handleMenuKey(e);
                return;
            }
            window.ComposerSettings.enter(e, input, () => {
                if (!menus.handleMenuKey(e)) sendMessage();
            });
        });

        // Auto-resize + slash menu + mention menu + send button state
        function onInputChange() {
            voice.restartVoiceAfterEdit();
            input.style.height = 'auto';
            input.style.height = Math.min(input.scrollHeight, 120) + 'px';
            menus.updateSlashMenu(document.body.classList.contains('main-job') ? '' : input.value);
            menus.updateMentionMenu();
            updateSendButton();
            // Targets come from the composer, so the schedule popover's state goes
            // stale as soon as this changes. It no-ops while the popover is closed.
            updateSchedulePopoverState();
        }
        input.addEventListener('input', onInputChange);
        // Voice typing doesn't always fire 'input' — catch with additional events
        input.addEventListener('compositionend', onInputChange);
        input.addEventListener('change', onInputChange);
        // Fallback poll for speech-to-text that bypasses all events
        let _lastInputVal = '';
        setInterval(() => {
            if (input.value !== _lastInputVal) {
                _lastInputVal = input.value;
                updateSendButton();
            }
        }, 300);
        updateSendButton();
    }

    function updateSendButton() {
        mentions.sync();
        const input = document.getElementById('input');
        const group = document.querySelector('.send-group');
        if (!input || !group) return;
        const disabled = !canSend(input.value.trim());
        group.classList.toggle('inactive', disabled);
        const send = document.getElementById('send');
        // A missing target still needs to receive clicks for the reminder.
        send.disabled = disabled && !missingTarget(input.value.trim());
        send.setAttribute('aria-disabled', String(disabled));
    }

    function canSend(text) {
        if (document.body?.classList.contains('main-job')) return window.Jobs.canSend(text);
        if (replies.replyingTo?.bound && window.Jobs?.enabled === false) return false;
        if (uploads.channelUploads || !text) return false;
        if (!uploads.pendingAttachments.length) {
            if (mentions.isRetained()) return false;
            if (SLASH_COMMANDS.some(({ cmd }) => cmd === text.toLowerCase())) return true;
        }
        return mentions.addressed(text);
    }

    function missingTarget(text) {
        return !!text && !uploads.channelUploads && !mentions.addressed(text);
    }

    // Capture text, files and reply together before either transport can yield.
    function captureDraft(attachments, reply) {
        const draft = document.getElementById('input').value;
        const payload = { text: draft.trim(), sender: state.username, attachments: [...attachments] };
        if (reply) payload.reply_to = reply.id;
        return { draft, payload };
    }

    let reminder;
    function sendMessage() {
        const job = document.body?.classList.contains('main-job');
        if (!job && state.activeChannel === 'system') return;
        const input = document.getElementById('input');
        const text = input.value.trim();
        const { replyingTo } = replies;

        if (!canSend(text)) {
            if (missingTarget(text)) {
                reminder?.cancel();
                const trigger = document.getElementById('recipient-trigger');
                const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                const highlight = { backgroundColor: '#ffbe59', color: '#211a12' };
                reminder = trigger.animate(reduced ? [highlight, highlight] : [{}, highlight, {}],
                    { duration: reduced ? 900 : 450, iterations: reduced ? 1 : 2 });
                input.focus();
            }
            return;
        }
        reminder?.cancel();
        if (job) return window.sendJobMessage();
        if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
            document.getElementById('attachment-status').textContent = 'Reconnecting. Your message has not been sent.';
            return;
        }

        if (replyingTo?.bound && replyingTo.channel !== state.activeChannel) {
            document.getElementById('attachment-status').textContent = `Return to #${replyingTo.channel} to send this Job reply.`;
            return;
        }
        const { payload } = captureDraft(uploads.pendingAttachments, replyingTo);
        state.ws.send(JSON.stringify({ ...payload, type: 'message', channel: state.activeChannel }));
        state.autoScroll = true;
        scrollToBottom();

        mentions.afterSend(text);
        voice.restartVoiceAfterEdit();
        input.style.height = 'auto';
        uploads.clearAttachments();
        replies.cancelReply();
        updateSendButton();
        input.focus();
    }

    return { setupInput, captureDraft, sendMessage, updateSendButton, menus, mentions, replies, uploads, voice };
}

if (typeof window !== "undefined") window.createChatComposer = createChatComposer;
