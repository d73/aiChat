const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const chat = fs.readFileSync(path.join(__dirname, '../../static/chat.js'), 'utf8').replace(/\r\n/g, '\n');
const timeline = fs.readFileSync(path.join(__dirname, '../../static/timeline.js'), 'utf8');

test('the timeline treats a legacy message clock as text', () => {
    let bubble;
    const context = vm.createContext({
        window: {},
        document: {
            getElementById: () => null,
            createElement: () => {
                let value = '';
                return {
                    dataset: {},
                    querySelector() { return { append() {} }; },
                    classList: { add() {} },
                    set textContent(text) { value = String(text).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'); },
                    get innerHTML() { return value; },
                    set innerHTML(html) { value = html; },
                };
            },
        },
        state: { username: 'fixture', agentConfig: {}, todos: {}, agentHats: {}, agentRoles: {}, activeChannel: 'general' },
        senderAppearance: (message) => ({ name: message.sender, color: '#555', avatar: '' }),
        renderMarkdown: (text) => text,
        todoAction: () => ({}), messageActionIcon: () => '',
        addCodeCopyButtons() {},
    });
    const escapeHtml = chat.match(/^function escapeHtml\([\s\S]*?\n}\n/m);
    assert.ok(escapeHtml, 'escapeHtml is present');
    vm.runInContext(escapeHtml[0], context);
    vm.runInContext(timeline, context);
    const { appendMessage } = context.window.createChatTimeline(context);
    appendMessage({ id: 1, sender: 'fixture', type: 'chat', text: 'Fixture', time: 'Before < noon & after' }, {
        history: true, skipDateDivider: true,
        container: { appendChild(element) { bubble = element; } },
    });
    assert.match(bubble.innerHTML, /class="msg-time">Before &lt; noon &amp; after<\/span>/);
});
