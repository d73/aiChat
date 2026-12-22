// Timeline owns rendering and viewport effects. Legacy chat code still owns transport and session state.
const {
    bubbleParts, appendMessage, dayFloatRefresh, setupScroll, scrollToBottom, updateScrollAnchor,
    repositionScrollAnchor, scrollToMessage, updateSystemRow, updateDecisionCard, preserveScroll: _preserveScroll,
} = window.createChatTimeline({
    state: {
        get autoScroll() { return autoScroll; },
        set autoScroll(value) { autoScroll = value; },
        get historyLoading() { return historyLoading; },
        get lastMessageDates() { return lastMessageDates; },
        get activeChannel() { return activeChannel; },
        get username() { return username; },
        get agentConfig() { return agentConfig; },
        get todos() { return todos; },
        get agentRoles() { return _agentRoles; },
        get agentHats() { return agentHats; },
        get soundEnabled() { return soundEnabled; },
        get channelUnread() { return channelUnread; },
    },
    senderAppearance, escapeHtml, renderMarkdown, attachmentMarkup,
    resolveBoundJobDecision, resolveDecision, addCodeCopyButtons,
    renderChannelTabs, mentionsUser, playNotificationSound, showToast, getTopVisibleMsgId: _getTopVisibleMsgId,
});
window.scrollToBottom = scrollToBottom;
window.scrollToMessage = scrollToMessage;
window.appendMessage = appendMessage;
window._preserveScroll = _preserveScroll;

window.bubbleParts = bubbleParts;
