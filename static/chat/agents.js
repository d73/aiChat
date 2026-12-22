// --- Agents ---

function applyAgentConfig(data) {
    _agentConfigReady = true;
    const previous = agentConfig;
    agentConfig = Object.create(null);
    agentNamesByIdentity = new Map();
    for (const [name, cfg] of Object.entries(data)) {
        const key = name.toLowerCase();
        agentConfig[key] = cfg;
        if (cfg.identity_id) agentNamesByIdentity.set(cfg.identity_id, key);
    }
    const currentName = name => {
        const identity = previous[name]?.identity_id;
        const current = identity ? agentNamesByIdentity.get(identity) : name;
        return current && agentConfig[current] && agentConfig[current].state !== 'pending' ? current : null;
    };
    composer.mentions.reconcileNames(currentName);
    refreshRuleRoster(agentConfig);
    const focusedPill = document.activeElement?.closest('#agent-status [data-agent]');
    const pillRow = focusedPill?.parentElement;
    const statusRow = document.getElementById('agent-status');
    const mentionRow = document.getElementById('mention-toggles');
    const statusScroll = statusRow.scrollLeft;
    const mentionScroll = mentionRow.scrollLeft;
    presenceUi.render();
    composer.mentions.buildMentionToggles();
    if (pillRow && !focusedPill.isConnected) {
        const name = focusedPill.dataset.agent;
        const restored = currentName(name) || name;
        [...pillRow.children].find(pill => pill.dataset.agent === restored)?.focus({ preventScroll: true });
    }
    statusRow.scrollLeft = statusScroll;
    mentionRow.scrollLeft = mentionScroll;
    alertControls.renderSoundSettings(agentConfig, presenceUi.orderedAgentEntries().map(([name]) => name));
    refreshAgentOrderLists(true);
    // Re-color any messages already rendered (e.g. from a reconnect)
    recolorMessages();
    updateJobReplyTargetUI();
    if (document.querySelector('#jobs-panel:not(.hidden) #jobs-list-view:not(.hidden)')) renderJobsList();
}

// Re-apply overrides to messages, status pills and mention buttons (e.g. after a remote change).
function refreshAgentColors() {
    for (const [name, cfg] of Object.entries(agentConfig || {})) {
        const c = colorOverrides[name] || cfg.color;
        if (!c) continue;
        const pill = document.getElementById(`status-${name}`);
        if (pill) pill.style.setProperty('--agent-color', c);
        document.querySelectorAll('.mention-toggle').forEach(b => {
            if (b.dataset.agent === name) b.style.setProperty('--agent-color', c);
        });
    }
    if (typeof recolorMessages === 'function') recolorMessages();
}

function recolorMessages() {
    const msgs = document.querySelectorAll('.message[data-sender]');
    for (const el of msgs) {
        const { agent, name, color, avatar, modelInfo } = senderAppearance(renderedSender(el));
        if (agent && el.dataset.senderIdentity) el.dataset.sender = name;
        const sender = el.querySelector('.msg-sender, .join-text strong, .summary-author, .proposal-author');
        if (!sender) continue;
        sender.textContent = name;
        const details = el.querySelector('.agent-model-info');
        if (details) details.textContent = modelInfo;
        if (!sender.classList.contains('message-header-name')) sender.style.color = color;
        const dot = el.querySelector('.join-dot');
        if (dot) dot.style.background = color;
        const bubble = el.querySelector('.chat-bubble');
        if (bubble) bubble.style.setProperty('--bubble-color', color);
        const wrap = el.querySelector('.avatar-wrap');
        if (wrap) {
            wrap.dataset.agent = agent || '';
            const icon = wrap.querySelector('.avatar');
            icon.style.backgroundColor = color;
            if (icon.innerHTML !== avatar) icon.innerHTML = avatar;
        }
        // Re-render markdown with updated mention colors and hashtags
        const textEl = el.querySelector('.msg-text');
        if (textEl && el.dataset.rawText) {
            const body = el.querySelector('.message-header')
                ? window.MessageHeaders.split(el.dataset.rawText).body : el.dataset.rawText;
            textEl.replaceChildren(renderMarkdown(body, { hashtags: true }));
            addCodeCopyButtons(el);
        }
    }
    window.MessageHeaders.refreshColors();
    updateAllHats();
    if (composer.replies.replyingTo) composer.replies.renderReplyPreview();
}

// --- Hats ---

function updateAllHats() {
    // Update hat overlays on all message avatars
    document.querySelectorAll('.avatar-wrap[data-agent]').forEach(wrap => {
        const agent = wrap.dataset.agent;
        const svg = agent && agentHats[agent];
        let overlay = wrap.querySelector('.hat-overlay');

        if (svg) {
            if (!overlay) {
                overlay = document.createElement('div');
                overlay.className = 'hat-overlay';
                wrap.appendChild(overlay);
            }
            overlay.dataset.agent = agent;
            if (overlay.innerHTML !== svg) overlay.innerHTML = svg;
        } else {
            if (overlay) overlay.remove();
        }
    });
}

// --- Hat drag-to-trash ---

const TRASH_SVG = `<svg viewBox="0 0 20 20" fill="none" width="20" height="20"><rect x="4" y="6" width="12" height="12" rx="1.5" stroke="currentColor" stroke-width="1.3"/><path d="M3 6h14" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><path d="M8 3h4v3H8z" stroke="currentColor" stroke-width="1.2"/><rect class="trash-lid" x="3" y="4.5" width="14" height="2" rx="0.5" fill="currentColor" style="transform-origin: 10px 5.5px"/></svg>`;

let hatDragState = null;  // { agent, ghostEl, originRect, trashEl, wrapEl }

document.addEventListener('mousedown', (e) => {
    const overlay = e.target.closest('.hat-overlay');
    if (!overlay || hatDragState) return;
    e.preventDefault();

    const agent = overlay.dataset.agent;
    const wrap = overlay.closest('.avatar-wrap');
    if (!wrap) return;

    const rect = overlay.getBoundingClientRect();

    // Create drag ghost (fixed position, follows cursor)
    const ghost = document.createElement('div');
    ghost.className = 'hat-drag-ghost';
    ghost.innerHTML = overlay.innerHTML;
    ghost.style.width = rect.width + 'px';
    ghost.style.height = rect.height + 'px';
    ghost.style.left = rect.left + 'px';
    ghost.style.top = rect.top + 'px';
    document.body.appendChild(ghost);

    // Hide original overlay
    overlay.style.visibility = 'hidden';

    // Create trash can to the left of the avatar-wrap
    const trash = document.createElement('div');
    trash.className = 'hat-trash';
    trash.innerHTML = TRASH_SVG;
    wrap.appendChild(trash);
    // Force reflow then show
    trash.offsetHeight;
    trash.classList.add('visible');

    hatDragState = { agent, ghostEl: ghost, originRect: rect, trashEl: trash, wrapEl: wrap, overlayEl: overlay };
});

document.addEventListener('mousemove', (e) => {
    if (!hatDragState) return;
    const { ghostEl, trashEl } = hatDragState;

    // Move ghost to follow cursor (centered on cursor)
    ghostEl.style.left = (e.clientX - ghostEl.offsetWidth / 2) + 'px';
    ghostEl.style.top = (e.clientY - ghostEl.offsetHeight / 2) + 'px';

    // Check proximity to trash for highlight
    const trashRect = trashEl.getBoundingClientRect();
    const ghostCX = e.clientX;
    const ghostCY = e.clientY;
    const overTrash = ghostCX >= trashRect.left - 12 && ghostCX <= trashRect.right + 12 &&
                      ghostCY >= trashRect.top - 12 && ghostCY <= trashRect.bottom + 12;
    trashEl.classList.toggle('hover', overTrash);
});

document.addEventListener('mouseup', (e) => {
    if (!hatDragState) return;
    const { agent, ghostEl, originRect, trashEl, wrapEl, overlayEl } = hatDragState;

    // Check if dropped on trash
    const trashRect = trashEl.getBoundingClientRect();
    const overTrash = e.clientX >= trashRect.left - 12 && e.clientX <= trashRect.right + 12 &&
                      e.clientY >= trashRect.top - 12 && e.clientY <= trashRect.bottom + 12;

    if (overTrash) {
        // Snap ghost to trash center, shrink, fade out
        ghostEl.style.transition = 'all 0.25s ease-in';
        ghostEl.style.left = (trashRect.left + trashRect.width / 2 - ghostEl.offsetWidth / 2) + 'px';
        ghostEl.style.top = (trashRect.top + trashRect.height / 2 - ghostEl.offsetHeight / 2) + 'px';
        ghostEl.style.transform = 'scale(0.2)';
        ghostEl.style.opacity = '0';

        // Chomp animation on trash
        trashEl.classList.remove('hover');
        trashEl.classList.add('chomping');

        // Send DELETE to server
        fetch(`/api/hat/${agent}`, {
            method: 'DELETE',
            headers: window.sessionHeaders(),
        }).catch(err => console.error('Hat delete failed:', err));

        // Cleanup after animation
        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            if (overlayEl) overlayEl.remove();
        }, 600);
    } else {
        // Return ghost to original position
        ghostEl.style.transition = 'all 0.3s ease';
        ghostEl.style.left = originRect.left + 'px';
        ghostEl.style.top = originRect.top + 'px';

        // Fade out trash
        trashEl.classList.remove('hover', 'visible');

        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            overlayEl.style.visibility = '';
        }, 300);
    }

    hatDragState = null;
});

// Cancel hat drag on Escape
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && hatDragState) {
        const { ghostEl, originRect, trashEl, overlayEl } = hatDragState;
        ghostEl.style.transition = 'all 0.3s ease';
        ghostEl.style.left = originRect.left + 'px';
        ghostEl.style.top = originRect.top + 'px';
        trashEl.classList.remove('hover', 'visible');
        setTimeout(() => {
            ghostEl.remove();
            trashEl.remove();
            overlayEl.style.visibility = '';
        }, 300);
        hatDragState = null;
    }
});

const presenceUi = window.createPresenceUi({
    readAgents: () => agentConfig,
    colorOverride: name => colorOverrides[name],
    escapeHtml,
    showPillPopover,
    saveAppearanceSettings,
    onOrderChange() {
        composer?.mentions.buildMentionToggles();
        refreshAgentOrderLists();
    },
    playAttentionSound(name) {
        if (soundEnabled) alertControls.playAttentionSound(name);
    },
    updateRole(name, role) {
        _agentRoles[name] = role;
        _syncBubbleRolePills(name);
    },
});
window.orderedAgentEntries = presenceUi.orderedAgentEntries;
window.orderAgentChoices = presenceUi.orderAgentChoices;
window.reorderAgentChildren = presenceUi.reorderAgentChildren;

function refreshAgentOrderLists(rosterChanged = false) {
    const sounds = document.getElementById('sound-settings');
    if (sounds) presenceUi.reorderAgentChildren(sounds, row => row.querySelector('.sound-select').dataset.agent);
    composer?.menus.refreshMentionOrder(rosterChanged);
    window.Jobs.refreshAgentOrder(rosterChanged);
    for (const select of document.querySelectorAll('#session-design-agent, .session-cast-select')) {
        const selected = select.value;
        presenceUi.reorderAgentChildren(select, option => option.value);
        select.value = selected;
    }
    const schedules = new Map(schedulesList.map(schedule => [schedule.id, schedule]));
    for (const row of document.querySelectorAll('#schedules-list .schedule-card')) {
        const schedule = schedules.get(row.dataset.id);
        if (schedule) row.querySelector('.schedule-targets').textContent = scheduleTargetsLabel(schedule);
    }
}
window.createWorkflowStatusPill = presenceUi.createStatusPill;
window.registerWorkflowStatusPill = presenceUi.registerWorkflowStatusPill;
