// --- Start ---

function initComposer() {
    composer = window.createChatComposer({
        state: {
            get ws() { return ws; },
            get username() { return username; },
            get activeChannel() { return activeChannel; },
            get agentConfig() { return agentConfig; },
            get agentConfigReady() { return _agentConfigReady; },
            get colorOverrides() { return colorOverrides; },
            set autoScroll(value) { autoScroll = value; },
        },
        escapeHtml, orderedAgentEntries: presenceUi.orderedAgentEntries, updateSchedulePopoverState, renderedSender, senderAppearance,
        uploadFiles, uploadAttachment, createAttachmentPreview, repositionScrollAnchor, scrollToBottom,
    });
    Object.assign(window, {
        chatComposer: composer,
        _onChannelSwitchMentions: composer.mentions.switchChannel,
        getMentionCandidates: composer.menus.getMentionCandidates,
        startReply(id, event) {
            if (activeChannel === 'system' || document.getElementById(`message-${id}`)?.dataset.channel === 'system') return;
            composer.replies.startReply(id, event);
        },
        cancelReply: composer.replies.cancelReply,
        uploadImage: composer.uploads.uploadImage,
        sendMessage: composer.sendMessage,
        toggleVoice: composer.voice.toggleVoice,
    });
}
