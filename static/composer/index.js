import { createMenus, SLASH_COMMANDS } from './menus.js?v=5';
import { createMentions } from './mentions.js?v=1';
import { createReplies } from './replies.js';
import { createUploads } from './uploads.js';
import { createVoiceInput } from './voice.js?v=1';

// The existing classic chat script creates the controller before its DOM-ready setup.
export function createChatComposer({ state, escapeHtml, orderedAgentEntries, updateSchedulePopoverState,
    renderedSender, senderAppearance, uploadFiles, uploadAttachment, createAttachmentPreview,
    repositionScrollAnchor, scrollToBottom, rememberMention }) {
    const voice = createVoiceInput();
    const mentions = createMentions({ state, orderedAgentEntries, updateSchedulePopoverState });
    const replies = createReplies({ renderedSender, senderAppearance, escapeHtml, selectReplyTarget: mentions.selectReplyTarget });
    const menus = createMenus({ orderedAgentEntries, escapeHtml, restartVoiceAfterEdit: voice.restartVoiceAfterEdit,
        sendMessage, rememberMention });
    const uploads = createUploads({ state, uploadFiles, uploadAttachment, createAttachmentPreview, repositionScrollAnchor, updateSendButton });

    function setupInput() {
        const input = document.getElementById('input');

        input.addEventListener('keydown', (e) => {
            if (menus.handleMenuKey(e)) return;
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                sendMessage();
            }
        });

        // Auto-resize + slash menu + mention menu + send button state
        function onInputChange() {
            voice.restartVoiceAfterEdit();
            input.style.height = 'auto';
            input.style.height = Math.min(input.scrollHeight, 120) + 'px';
            menus.updateSlashMenu(input.value);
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
        const input = document.getElementById('input');
        const group = document.querySelector('.send-group');
        if (!input || !group) return;
        const hasContent = input.value.trim().length > 0 || uploads.pendingAttachments.length > 0;
        group.classList.toggle('inactive', !hasContent || uploads.channelUploads > 0);
        document.getElementById('send').disabled = uploads.channelUploads > 0;
    }

    function sendMessage() {
        if (state.activeChannel === 'system') return;
        const input = document.getElementById('input');
        let text = input.value.trim();
        const { replyingTo } = replies;

        if (uploads.channelUploads > 0 || (!text && uploads.pendingAttachments.length === 0)) return;
        if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
            document.getElementById('attachment-status').textContent = 'Reconnecting. Your message has not been sent.';
            return;
        }

        // Prepend active mention toggles if the message doesn't already mention them
        // Skip for recognized slash commands (e.g. /clear, /continue)
        let skipMentions = false;
        if (text.startsWith('/')) {
            const cmdWord = text.split(/\s/)[0].toLowerCase();
            const matchedCmd = SLASH_COMMANDS.find(c => c.cmd.startsWith(cmdWord) || cmdWord.startsWith(c.cmd));
            if (matchedCmd) {
                skipMentions = true;
            }
            // Commands that need an @mention — show hint and keep command in input
            if (matchedCmd && matchedCmd.needsMention && !/@\w[\w-]*/.test(text)) {
                const canonical = matchedCmd.cmd;
                input.value = canonical + ' @';
                input.focus();
                input.setSelectionRange(input.value.length, input.value.length);
                menus.showSlashHint(`Tag an agent: ${canonical} @claude`);
                // Trigger mention autocomplete for the '@'
                input.dispatchEvent(new Event('input', { bubbles: true }));
                return;
            }
        }
        if (replyingTo?.bound && replyingTo.channel !== state.activeChannel) {
            document.getElementById('attachment-status').textContent = `Return to #${replyingTo.channel} to send this Job reply.`;
            return;
        }
        if (mentions.activeMentions.size > 0 && text && !skipMentions && !replyingTo?.bound) {
            // A longer ID or a mention shown as code does not reach this agent.
            const visible = text.replace(/(`+)([\s\S]*?)\1/g, '');
            const mentioned = new Set(visible.toLowerCase().match(/@[\p{L}\p{N}_-]+/gu) || []);
            const missing = [...mentions.activeMentions].filter(name => !mentioned.has(`@${name}`));
            if (missing.length > 0) {
                text = missing.map(n => `@${n}`).join(' ') + ' ' + text;
            }
        }

        const payload = {
            type: 'message',
            text: text,
            sender: state.username,
            channel: state.activeChannel,
            attachments: uploads.pendingAttachments,
        };
        if (replyingTo) {
            payload.reply_to = replyingTo.id;
        }

        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
            state.ws.send(JSON.stringify(payload));
            state.autoScroll = true;
            scrollToBottom();
        }

        input.value = '';
        voice.restartVoiceAfterEdit();
        input.style.height = 'auto';
        uploads.clearAttachments();
        replies.cancelReply();
        updateSendButton();
        input.focus();
    }

    return { setupInput, sendMessage, updateSendButton, menus, mentions, replies, uploads, voice };
}

if (typeof window !== "undefined") window.createChatComposer = createChatComposer;
