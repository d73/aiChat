const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const chat = require('./browser/chat-source.cjs');
function section(start, end) {
    return chat.slice(chat.indexOf(start), chat.indexOf(end, chat.indexOf(start)));
}

const mentionsSource = fs.readFileSync(path.join(__dirname, '..', 'static', 'composer', 'mentions.js'), 'utf8').replaceAll('export ', '');
const repliesSource = fs.readFileSync(path.join(__dirname, '..', 'static', 'composer', 'replies.js'), 'utf8').replaceAll('export ', '');
const message = { dataset: { sender: 'c7', rawText: 'Earlier message' } };
const preview = {};
const elements = {
    'reply-preview': preview,
    input: { value: '', focus() {} },
    'agent-status': { scrollLeft: 0 },
    'mention-toggles': { scrollLeft: 0 },
};
const document = {
    querySelector: selector => selector.startsWith('.message') ? message : null,
    getElementById: id => elements[id],
};
const context = vm.createContext({
    document, activeChannel: 'general',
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
    section('function resolveAgent(', 'function agentColorOverride('),
    section('function applyAgentConfig(', '// Re-apply overrides'),
    mentionsSource,
    repliesSource,
].join('\n'), context);
const mentions = {
    reconcileNames(fn) { elements.input.value = context.renameRecipients(elements.input.value, fn); },
    selectReplyTarget(...args) {
        elements.input.value = context.editRecipients(elements.input.value, context.replyRecipients(context.agentConfig, ...args));
    },
};
const replies = context.createReplies({ ...context, selectReplyTarget: mentions.selectReplyTarget });
context.composer = { mentions: { reconcileNames: mentions.reconcileNames, buildMentionToggles() {} }, replies };

const roster = {
    'build-agent': { identity_id: 'original-agent', base: 'codex', color: 'codex-color' },
    c7: { identity_id: 'new-agent', base: 'claude', color: 'claude-color' },
};
context.applyAgentConfig(roster);
Object.assign(message.dataset, { senderKind: 'agent', senderIdentity: 'original-agent', senderBase: 'codex' });
replies.startReply(1);
assert.deepEqual([...context.draftRecipients(elements.input.value).targets], ['build-agent']);
assert.match(preview.innerHTML, /build-agent/);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'codex-avatar');

// The new roster can arrive before the rename event. The open reply and draft
// selections should already follow the verified identity, even when its old ID is reused.
context.applyAgentConfig({
    ...roster,
    'build-agent': { ...roster.c7, identity_id: 'replacement-agent' },
    'new-builder': roster['build-agent'],
});
assert.deepEqual([...context.draftRecipients(elements.input.value).targets], ['new-builder']);
assert.match(preview.innerHTML, /new-builder/);

elements.input.value = '';
context.applyAgentConfig({ c7: roster.c7 });
replies.startReply(1);
assert.deepEqual([...context.draftRecipients(elements.input.value).targets], []);
const offline = context.senderAppearance(context.renderedSender(message));
assert.equal(offline.agent, null);
assert.equal(offline.color, 'offline-codex');
assert.equal(offline.avatar, 'codex-avatar');

// The same handle can return with a new session after restart.
context.applyAgentConfig({ a5: { base: 'codex', identity_id: 'new-session' }, c7: roster.c7 });
Object.assign(message.dataset, { sender: 'a5', senderIdentity: 'old-session' });
elements.input.value = '@c7 hello';
replies.startReply(1);
assert.equal(elements.input.value, '@a5 hello');
assert.equal(context.senderAppearance(context.renderedSender(message)).agent, null);
context.applyAgentConfig({ a5: { base: 'codex', identity_id: 'new-session', state: 'pending' } });
elements.input.value = '';
replies.startReply(1);
assert.equal(elements.input.value, '');

const prefixRoster = { c7: roster.c7, 'c7-build': roster['build-agent'] };
for (const entries of [Object.entries(prefixRoster), Object.entries(prefixRoster).reverse()]) {
    context.applyAgentConfig(Object.fromEntries(entries));
    elements.input.value = '@c7 ';
    Object.assign(message.dataset, { sender: 'c7-build-notes', senderKind: '', senderIdentity: '', senderBase: '' });
    replies.startReply(1);
    assert.deepEqual([...context.draftRecipients(elements.input.value).targets], []);
    assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'user-avatar');
}

context.applyAgentConfig(roster);
elements.input.value = '@build-agent ';
Object.assign(message.dataset, { sender: 'c7', senderKind: 'human' });
replies.startReply(1);
assert.deepEqual([...context.draftRecipients(elements.input.value).targets], []);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'user-avatar');

context.applyAgentConfig({ a1: {}, a2: {}, a3: {}, a4: {} });
message.dataset.rawText = '@a3 @a2 @a1 @A2 ignore `@a4`';
elements.input.value = '@a4 follow up';
replies.startReply(1);
assert.equal(elements.input.value, '@a1 @a2 @a3 follow up');

context.applyAgentConfig(roster);
elements.input.value = '';
message.dataset.senderKind = '';
replies.startReply(1);
assert.deepEqual([...context.draftRecipients(elements.input.value).targets], ['c7']);
assert.equal(context.senderAppearance(context.renderedSender(message)).avatar, 'claude-avatar');
assert.equal(context.resolveAgent('constructor'), null);
console.log('Reply identity checks passed');
