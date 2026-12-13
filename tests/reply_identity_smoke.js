const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const chat = fs.readFileSync(path.join(__dirname, '..', 'static', 'chat.js'), 'utf8');
function section(start, end) {
    return chat.slice(chat.indexOf(start), chat.indexOf(end, chat.indexOf(start)));
}

const mentionsSource = fs.readFileSync(path.join(__dirname, '..', 'static', 'composer', 'mentions.js'), 'utf8').replace('export ', '');
const repliesSource = fs.readFileSync(path.join(__dirname, '..', 'static', 'composer', 'replies.js'), 'utf8').replace('export ', '');
const storage = new Map([['dchatroom-channel-mentions', JSON.stringify({ work: { agents: ['build-agent'], ts: Date.now() } })]]);
const message = { dataset: { sender: 'c7', rawText: 'Earlier message' } };
const preview = {};
const chips = ['build-agent', 'c7'].map(name => ({
    dataset: { agent: name },
    classList: new Set(),
}));
for (const chip of chips) chip.classList.remove = chip.classList.delete;
const elements = {
    'reply-preview': preview,
    input: { focus() {} },
    'agent-status': { scrollLeft: 0 },
    'mention-toggles': { scrollLeft: 0 },
};
const document = {
    querySelector: selector => selector.startsWith('.message') ? message : null,
    querySelectorAll: selector => selector === '.mention-toggle' ? chips : [],
    getElementById: id => elements[id],
};
const context = vm.createContext({
    document, activeChannel: 'general',
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
    agentConfig: {}, agentNamesByIdentity: new Map(), colorOverrides: {},
    baseColors: { codex: { color: 'offline-codex' } },
    BRAND_AVATARS: { codex: 'codex-avatar', claude: 'claude-avatar' },
    USER_AVATAR: 'user-avatar',
    presenceUi: { render() {}, orderedAgentEntries: () => [] }, alertControls: { renderSoundSettings() {} },
    refreshRuleRoster() {}, refreshAgentOrderLists() {},
    recolorMessages() { if (replies.replyingTo) replies.renderReplyPreview(); }, updateJobReplyTargetUI() {},
    escapeHtml: String,
});
vm.runInContext([
    section('function resolveAgent(', 'function colorMentions('),
    section('function applyAgentConfig(', '// Re-apply overrides'),
    mentionsSource,
    repliesSource,
].join('\n'), context);
const mentions = context.createMentions({ state: context });
const replies = context.createReplies({ ...context, selectReplyTarget: mentions.selectReplyTarget });
context.composer = { mentions: { reconcileNames: mentions.reconcileNames, buildMentionToggles() {} }, replies };

const roster = {
    'build-agent': { identity_id: 'original-agent', base: 'codex', color: 'codex-color' },
    c7: { identity_id: 'new-agent', base: 'claude', color: 'claude-color' },
};
context.applyAgentConfig(roster);
Object.assign(message.dataset, { senderKind: 'agent', senderIdentity: 'original-agent', senderBase: 'codex' });
replies.startReply(1);
assert.deepEqual([...mentions.activeMentions], ['build-agent']);
assert.match(preview.innerHTML, /build-agent/);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'codex-avatar');

// The new roster can arrive before the rename event. The open reply and sticky
// selections should already follow the verified identity, even when its old ID is reused.
context.applyAgentConfig({
    ...roster,
    'build-agent': { ...roster.c7, identity_id: 'replacement-agent' },
    'new-builder': roster['build-agent'],
});
assert.deepEqual([...mentions.activeMentions], ['new-builder']);
assert.deepEqual(JSON.parse(storage.get('dchatroom-channel-mentions')).work.agents, ['new-builder']);
assert.match(preview.innerHTML, /new-builder/);

context.applyAgentConfig({ c7: roster.c7 });
replies.startReply(1);
assert.deepEqual([...mentions.activeMentions], []);
const offline = context.senderAppearance(context.renderedSender(message));
assert.equal(offline.agent, null);
assert.equal(offline.color, 'offline-codex');
assert.equal(offline.avatar, 'codex-avatar');

const prefixRoster = { c7: roster.c7, 'c7-build': roster['build-agent'] };
for (const entries of [Object.entries(prefixRoster), Object.entries(prefixRoster).reverse()]) {
    context.applyAgentConfig(Object.fromEntries(entries));
    mentions.activeMentions.add('c7');
    Object.assign(message.dataset, { sender: 'c7-build-notes', senderKind: '', senderIdentity: '', senderBase: '' });
    replies.startReply(1);
    assert.deepEqual([...mentions.activeMentions], ['c7']);
    assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'user-avatar');
}

context.applyAgentConfig(roster);
mentions.activeMentions.clear();
mentions.activeMentions.add('build-agent');
Object.assign(message.dataset, { sender: 'c7', senderKind: 'human' });
replies.startReply(1);
assert.deepEqual([...mentions.activeMentions], ['build-agent']);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'user-avatar');

message.dataset.senderKind = '';
replies.startReply(1);
assert.deepEqual([...mentions.activeMentions], ['c7']);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'claude-avatar');
assert.equal(context.resolveAgent('constructor'), null);
console.log('Reply identity checks passed');
