// Run with: node --test tests/browser/send_scroll.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../static/composer/index.js'), 'utf8').replace(/\r\n/g, '\n');
const menuSource = fs.readFileSync(path.join(__dirname, '../../static/composer/menus.js'), 'utf8').replace(/\r\n/g, '\n');
const start = source.indexOf('function sendMessage() {');
const end = source.indexOf('\n    }\n', start) + '\n    }'.length;
assert.ok(start >= 0 && end > start);
const sendMessage = source.slice(source.indexOf('function canSend('), end);
const { hasRecipient } = require('../../static/composer/mentions.js');

function setup({ text = '@builder hello', open = true, uploads = 0, throws = false } = {}) {
    const input = { value: text, style: {}, focus() {}, setSelectionRange() {}, dispatchEvent() {} };
    const status = { textContent: '' }, sent = [];
    let jumps = 0;
    const ctx = vm.createContext({
        document: { getElementById(id) { return id === 'input' ? input : status; } },
        uploads: { channelUploads: uploads, pendingAttachments: [], clearAttachments() {} },
        menus: {}, voice: { restartVoiceAfterEdit() {} },
        mentions: { isRetained: () => false, afterSend() { input.value = ''; },
            addressed: text => hasRecipient(text, ['builder', 'builder-tools', 'named']) }, replies: { replyingTo: null, cancelReply() {} },
        state: { username: 'Derek', activeChannel: 'general', autoScroll: false,
            ws: { readyState: open ? 1 : 0, send(value) { if (throws) throw new Error('send failed'); sent.push(JSON.parse(value)); } } },
        window: { matchMedia: () => ({ matches: false }) },
        WebSocket: { OPEN: 1 }, SLASH_COMMANDS: [],
        scrollToBottom() { jumps++; }, updateSendButton() {},
    });
    status.animate = (_, options) => { status.flashes = options.iterations; };
    vm.runInContext(sendMessage, ctx);
    return { ctx, input, status, sent, jumps: () => jumps };
}

test('sending a message resumes auto-scroll and jumps to the latest message', () => {
    const s = setup();
    s.ctx.sendMessage();
    assert.equal(s.sent[0].text, '@builder hello');
    assert.equal(s.ctx.state.autoScroll, true);
    assert.equal(s.jumps(), 1);
    assert.equal(s.input.value, '');
});

test('send never restores deleted recipients', () => {
    for (const [text, expected] of [
        ['@builder-tools hello', '@builder-tools hello'],

        ['@Builder hello', '@Builder hello'],
    ]) {
        const s = setup({ text });

        s.ctx.sendMessage();
        assert.equal(s.sent[0].text, expected);
    }
});

test('empty, uploading, disconnected, and failed sends do not change the reading position', () => {
    for (const options of [{ text: ' ' }, { uploads: 1 }, { open: false }, { throws: true }]) {
        const s = setup(options);
        if (options.throws) assert.throws(() => s.ctx.sendMessage(), /send failed/);
        else s.ctx.sendMessage();
        assert.equal(s.ctx.state.autoScroll, false);
        assert.equal(s.jumps(), 0);
        if (options.text !== ' ') assert.equal(s.input.value, '@builder hello');
    }
});

test('operational commands send once without adding the selected mention', () => {
    const commands = menuSource.slice('export '.length, menuSource.indexOf('\n];') + 3);
    const parsed = vm.runInNewContext(commands + '\nSLASH_COMMANDS');
    for (const text of ['/ping', '/status', '/summary', '/summarise', '/status\t ', '/ping @named']) {
        const s = setup({ text });
        s.ctx.SLASH_COMMANDS = parsed;

        s.ctx.sendMessage();
        assert.deepEqual(s.sent.map(message => message.text), [text.trim()]);
        assert.equal(s.input.value, '');
    }
});

test('send rejects drafts without a real recipient even with attachments', () => {
    for (const text of ['', 'hello', 'me@builder.com', '`@builder`', '@unknown hi', '@builder2']) {
        const s = setup({ text });
        s.ctx.uploads.pendingAttachments.push({});
        s.ctx.sendMessage();
        assert.equal(s.sent.length, 0);
        assert.equal(s.status.flashes, text ? 2 : undefined);
        assert.equal(s.input.value, text);
    }
});
