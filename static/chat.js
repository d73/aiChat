// --- Init ---

function init() {
    detectPlatform();
    fetchRoles();
    connectWebSocket();
    composer.setupInput();
    window.SystemChannel.setup();
    composer.uploads.setupDragDrop();
    composer.uploads.setupPaste();
    setupScroll();
    setupSidePanelGrips();
    setupSettingsKeys();
    window.WebPortSettings?.setup();
    setupThemeSettings();
    window.VisibleControls.setup(saveAppearanceSettings, openSettingsFromRoomMenu, closeHiddenPanels);
    presenceUi.setup();
    const sendRoomSettings = (data, requestId) => {
        if (ws?.readyState !== WebSocket.OPEN) throw new Error('The room is reconnecting. Try again shortly.');
        ws.send(JSON.stringify({ type: 'update_settings', data, typography_request_id: requestId }));
    };
    window.HeaderToolbar.setup(saveAppearanceSettings, sendRoomSettings, revision => {
        if (ws?.readyState !== WebSocket.OPEN) return false;
        ws.send(JSON.stringify({ type: 'operator_activity', revision }));
        return true;
    });
    setupUserColorSetting();
    alertControls.setup(sendRoomSettings);
    if (window.ChannelAttention) window.ChannelAttention.setup();
    setupKeyboardShortcuts();
    RulesPanel.init();
    Jobs.init(() => window.VisibleControls.afterSettings(restoreSidePanel), revealLinkedJobPanel);
    Sessions.init();
    Channels.init();
}

document.addEventListener('DOMContentLoaded', function() { initComposer(); init(); initHelpTour(); });
