// --- Date dividers ---

function resolveAgent(name) {
    const key = name.toLowerCase();
    return Object.hasOwn(agentConfig, key) ? key : null;
}

function senderAppearance({ sender, sender_kind, sender_identity, sender_base }) {
    const human = sender_kind === 'human';
    const agent = human ? null : sender_identity
        ? agentNamesByIdentity.get(sender_identity) || null
        : resolveAgent(sender);
    const cfg = agent ? agentConfig[agent] : null;
    const base = human ? null : (cfg?.base || sender_base);
    const baseColor = base && Object.hasOwn(baseColors, base) ? baseColors[base].color : null;
    const override = agent && Object.hasOwn(colorOverrides, agent) ? colorOverrides[agent] : null;
    const color = sender.toLowerCase() === 'system' && !human ? 'var(--system-color)'
        : override || cfg?.color || baseColor || 'var(--user-color)';
    return {
        agent,
        name: agent || sender,
        modelInfo: [cfg?.model, cfg?.effort].filter(Boolean).join(' · '),
        color,
        avatar: base && Object.hasOwn(BRAND_AVATARS, base) ? BRAND_AVATARS[base] : USER_AVATAR,
    };
}

function renderedSender(el) {
    return {
        sender: el.dataset.sender,
        sender_kind: el.dataset.senderKind,
        sender_identity: el.dataset.senderIdentity,
        sender_base: el.dataset.senderBase,
    };
}

// The user's colour override for an agent, shared with the Job recipient picker.
function agentColorOverride(name) {
    return Object.hasOwn(colorOverrides, name) ? colorOverrides[name] : undefined;
}
window.agentColorOverride = agentColorOverride;

function getColor(sender) {
    return senderAppearance(typeof sender === 'string' ? { sender } : sender).color;
}

function mentionNode([text, name]) {
    const mention = document.createElement('span');
    mention.className = 'mention';
    mention.textContent = text;
    const lower = name.toLowerCase();
    if (lower === 'both' || lower === 'all') {
        mention.style.color = 'var(--accent)';
    } else {
        const resolved = resolveAgent(lower);
        mention.style.color = resolved ? getColor(resolved) : 'var(--user-color)';
    }
    return [mention];
}

function knownChannelHashtag(candidate) {
    const lower = candidate.toLowerCase();
    let length = 0;
    for (const channel of channelList) {
        if (channel.length <= length || !lower.startsWith(channel) || /^[0-9]+$/.test(channel)) continue;
        if (/^\.*$/.test(lower.slice(channel.length))) length = channel.length;
    }
    return candidate.slice(0, length);
}

// Style #hashtags in rendered message text
function styleHashtags(content) {
    decorateMarkdownText(content, /(^|\s)#([A-Za-z0-9._-]+)/g, ([, prefix, candidate]) => {
        const known = knownChannelHashtag(candidate);
        const tag = known || candidate.replace(/\.+$/, '');
        if (!known && !/^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(tag)) return null;
        const span = document.createElement('span');
        span.className = 'msg-hashtag';
        span.textContent = '#' + tag;
        if (['clear', 'off', 'none', 'end'].includes(tag.toLowerCase())) span.style.opacity = '0.5';
        return [prefix, span, candidate.slice(tag.length)];
    });
}

// --- Helpers ---


function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}
window.escapeHtml = escapeHtml;
