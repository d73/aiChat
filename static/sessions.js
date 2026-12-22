import { createActiveSessionPanel } from './sessions/active-panel.js?v=2';
import { syncSessionCastRole } from './sessions/cast.js?v=2';
import {
    dismissDraft, dismissDraftChanges, launchDraftSession, requestDraftChanges,
    runDraft, saveDraft, submitDraftChanges,
} from './sessions/draft-actions.js?v=5';
import {
    fetchSessionTemplates, launchSessionWithCast, sendDesignRequest, sessionCastBack,
    showCastPreview, showSessionLauncher, toggleDeleteSessionTemplateConfirm,
} from './sessions/launcher.js?v=5';
import { scrollToSessionOutput, sessionMessageRenderers } from './sessions/message-renderers.js';

const panel = createActiveSessionPanel(window.Hub, window.Store);
panel.mount();

// Preserve the classic chat caller and the existing inline controls.
window.Sessions = {
    init() {
        fetchSessionTemplates();
        panel.init();
    },
    destroy: panel.destroy,
};
Object.assign(window._messageRenderers ??= {}, sessionMessageRenderers);
Object.assign(window, {
    dismissDraft,
    dismissDraftChanges,
    jumpToSessionChannel: panel.jumpToSessionChannel,
    launchDraftSession,
    launchSessionWithCast,
    requestDraftChanges,
    runDraft,
    saveDraft,
    scrollToSessionOutput,
    sendDesignRequest,
    sessionCastBack,
    showCastPreview,
    showSessionLauncher,
    submitDraftChanges,
    syncSessionCastRole,
    toggleDeleteSessionTemplateConfirm,
    toggleEndSessionConfirm: panel.toggleEndSessionConfirm,
});
