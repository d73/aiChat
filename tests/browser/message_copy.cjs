const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../static/chat.js'), 'utf8');
const sectionStart = source.indexOf('function copySelectedText(');
const sectionEnd = source.indexOf('// --- Todos ---', sectionStart);
const code = source.slice(sectionStart, sectionEnd);
const codeButtonsStart = source.indexOf('function addCodeCopyButtons(');
const codeButtonsEnd = source.indexOf('// Render saved history', codeButtonsStart);
const codeButtons = source.slice(codeButtonsStart, codeButtonsEnd);

function fixture({ clipboard, legacy = true } = {}) {
    const feedback = [];
    const commands = [];
    const fallbackText = [];
    const classes = new Set();
    const button = { classList: classes };
    const message = {
        dataset: { rawText: '**hello**' },
        querySelector: selector => selector === '.bubble-copy' ? button : { innerHTML: '<b>hello</b>' },
    };
    let refocus = 0;
    let removed = 0;
    const document = {
        activeElement: { isConnected: true, focus() { refocus++; } },
        querySelector: () => message,
        getSelection: () => null,
        body: { appendChild() {} },
        createElement(tag) {
            if (tag === 'button') return {};
            return {
                style: {},
                setAttribute() {},
                select() { fallbackText.push(this.value); },
                remove() { removed++; },
            };
        },
        execCommand(command) { commands.push(command); return legacy; },
    };
    const context = vm.createContext({
        document, navigator: { clipboard }, Blob,
        ClipboardItem: class { constructor(types) { this.types = types; } },
        showToast: (...args) => feedback.push(args), setTimeout() {}, clearTimeout() {},
    });
    vm.runInContext(code + codeButtons, context);
    return { context, classes, commands, fallbackText, feedback, cleanup: () => [refocus, removed] };
}

async function clickCodeCopy(fixture, blockText, codeText) {
    let button;
    const block = {
        style: {},
        get textContent() { return blockText + (button?.textContent ?? ''); },
        querySelector(selector) {
            if (selector === '.code-copy-btn') return button;
            if (codeText !== undefined) return { textContent: codeText };
            return null;
        },
        appendChild(child) { button = child; },
    };
    fixture.context.addCodeCopyButtons({ querySelectorAll: () => [block] });
    await button.onclick({ stopPropagation() {} });
    return button.textContent;
}

test('copies a message when the browser does not expose the Clipboard API', async () => {
    const f = fixture();
    await f.context.copyMessage(1);
    assert.deepEqual(f.commands, ['copy']);
    assert.deepEqual(f.cleanup(), [1, 1]);
    assert.ok(f.classes.has('copied'));
});

test('rich clipboard rejection falls back to raw Markdown', async () => {
    const clipboard = {
        async write() { throw new Error('HTML denied'); },
        async writeText(value) { assert.equal(value, '**hello**'); },
    };
    const f = fixture({ clipboard, legacy: false });
    await f.context.copyMessage(1);
    assert.deepEqual(f.commands, []);
    assert.ok(f.classes.has('copied'));
});

test('keeps both formats on the normal rich-copy path', async () => {
    const f = fixture({ clipboard: {
        async write([item]) {
            assert.equal(await item.types['text/html'].text(), '<b>hello</b>');
            assert.equal(await item.types['text/plain'].text(), '**hello**');
        },
    } });
    await f.context.copyMessage(1);
    assert.ok(f.classes.has('copied'));
    assert.deepEqual(f.commands, []);
});

test('reports a blocked clipboard without showing false success', async () => {
    const f = fixture({ clipboard: { async writeText() { throw new Error('Blocked'); } }, legacy: false });
    await f.context.copyMessage(1);
    assert.equal(f.classes.has('copied'), false);
    assert.match(f.feedback[0][0], /could not copy/i);
});

test('code copy falls back to the exact pre text when the Clipboard API is missing', async () => {
    const f = fixture();
    const text = '  alpha\n    bravo\n  ';
    assert.equal(await clickCodeCopy(f, text), 'copied!');
    assert.deepEqual(f.fallbackText, [text]);
    assert.deepEqual(f.commands, ['copy']);
});

test('code copy keeps an empty code block empty when writeText rejects', async () => {
    const attempted = [];
    const f = fixture({ clipboard: {
        async writeText(text) {
            attempted.push(text);
            throw new Error('Denied');
        },
    } });
    assert.equal(await clickCodeCopy(f, '\n', ''), 'copied!');
    assert.deepEqual(attempted, ['']);
    assert.deepEqual(f.fallbackText, ['']);
});

test('code copy reports failure when both copy methods fail', async () => {
    const f = fixture({
        clipboard: { async writeText() { throw new Error('Denied'); } },
        legacy: false,
    });
    assert.equal(await clickCodeCopy(f, 'code', 'code'), 'failed');
    assert.deepEqual(f.commands, ['copy']);
});
