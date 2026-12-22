// Run with: node --test tests/browser/scroll_anchor.cjs (no browser dependencies).
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../static/timeline.js'), 'utf8');

function setup() {
    const classes = new Set(['hidden']);
    const badge = { style: {} };
    const status = { textContent: '' };
    const anchor = {
        classList: { add: name => classes.add(name), remove: name => classes.delete(name) },
        style: {
            setProperty(key, value) { this[key] = value; },
            removeProperty(key) { delete this[key]; },
        }, querySelector: () => badge,
    };
    const events = {}, observers = [], messages = { appendChild() {} }, contentArea = {};
    const state = { autoScroll: false, historyLoading: false, activeChannel: 'general' };
    let jumps = 0;
    const timeline = {
        clientHeight: 500, scrollHeight: 2000, scrollTop: 900,
        addEventListener: (name, fn) => { events[name] = fn; },
        getBoundingClientRect: () => ({ left: 0, width: 900 }),
        scrollTo({ top }) {
            jumps++;
            this.scrollTop = Math.min(top, this.scrollHeight - this.clientHeight);
        },
    };
    const context = vm.createContext({
        requestAnimationFrame() {},
        window: { addEventListener() {} },
        MutationObserver: class { observe() {} },
        document: {
            addEventListener() {},
            getElementById: id => ({ timeline, messages, 'scroll-anchor': anchor, 'unread-message-status': status }[id]),
            createElement: tag => tag === 'canvas' ? { getContext: () => ({}) } : ({ closest: () => null, dataset: {}, classList: { add() {} } }),
            querySelector: selector => selector === 'footer' ? { offsetHeight: 100 } : contentArea,
        },
        ResizeObserver: class {
            constructor(fn) { this.fn = fn; }
            observe(element) { observers.push({ element, fn: this.fn }); }
        },
    });
    vm.runInContext(source, context);
    const view = context.window.createChatTimeline({
        state, escapeHtml: (text) => text,
        senderAppearance: () => ({}),
    });
    view.setupScroll();
    for (let id = 1; id <= 3; id++) {
        view.appendMessage({ id, type: 'system', text: 'New message' }, { skipDateDivider: true });
    }
    context.scrollToBottom = view.scrollToBottom;
    const run = code => vm.runInContext(code, context);
    function resize(element) {
        const observed = observers.filter(entry => entry.element === element);
        assert.ok(observed.length, 'Element must be observed for resize');
        for (const entry of observed) entry.fn();
    }
    return { timeline, messages, state, badge, events, run, resize, update: view.updateScrollAnchor,
        hidden: () => {
            assert.equal(anchor.style.display === 'none', classes.has('hidden'));
            return classes.has('hidden');
        }, jumps: () => jumps };
}

test('arrow requires strictly more than one viewport below the current position', () => {
    const s = setup();
    for (const [distance, hidden] of [[0, true], [60, true], [499, true], [500, true], [501, false], [1000, false]]) {
        s.timeline.scrollTop = s.timeline.scrollHeight - s.timeline.clientHeight - distance;
        s.update();
        assert.equal(s.hidden(), hidden, `distance ${distance}`);
    }
    assert.equal(s.badge.textContent, 3);
    assert.equal(s.badge.style.display, 'flex');
});

test('viewport growth hides the arrow and shrinking restores it without a scroll event', () => {
    const s = setup();
    s.update();
    assert.equal(s.hidden(), false); // 600px below a 500px viewport
    s.timeline.clientHeight = 700;
    s.resize(s.timeline);
    assert.equal(s.hidden(), true); // 400px below a 700px viewport
    s.timeline.clientHeight = 500;
    s.resize(s.timeline);
    assert.equal(s.hidden(), false);
    assert.equal(s.timeline.scrollTop, 900);
    assert.equal(s.jumps(), 0);
});

test('content growth and shrinkage refresh visibility while scrolled up', () => {
    const s = setup();
    s.timeline.scrollTop = 1100;
    s.update();
    assert.equal(s.hidden(), true); // 400px below
    s.timeline.scrollHeight = 2200;
    s.resize(s.messages);
    assert.equal(s.hidden(), false); // image load adds 200px
    s.timeline.scrollHeight = 2000;
    s.resize(s.messages);
    assert.equal(s.hidden(), true);
    assert.equal(s.timeline.scrollTop, 1100);
    assert.equal(s.jumps(), 0);
});

test('resize keeps bottom pinning and clears unread count when auto-scroll is active', () => {
    const s = setup();
    s.state.autoScroll = true;
    s.timeline.scrollHeight = 2400;
    s.resize(s.messages);
    assert.equal(s.timeline.scrollTop, 1900);
    s.timeline.clientHeight = 700;
    s.resize(s.timeline);
    assert.equal(s.timeline.scrollTop, 1700);
    assert.equal(s.hidden(), true);
    s.state.autoScroll = false;
    s.timeline.scrollTop = 0;
    s.update();
    assert.equal(s.badge.textContent, 0);
    assert.equal(s.badge.style.display, 'none');
    assert.equal(s.jumps(), 2);
});

test('loading history suppresses bottom pinning during resize', () => {
    const s = setup();
    s.state.autoScroll = true;
    s.state.historyLoading = true;
    s.resize(s.messages);
    s.resize(s.timeline);
    assert.equal(s.timeline.scrollTop, 900);
    assert.equal(s.hidden(), true);
    s.state.autoScroll = false;
    s.update();
    assert.equal(s.badge.textContent, 3);
    assert.equal(s.hidden(), false);
    assert.equal(s.jumps(), 0);
});

test('arrow click jumps to bottom, clears unread count and resumes scroll tracking', () => {
    const s = setup();
    const html = fs.readFileSync(path.join(__dirname, '../../static/index.html'), 'utf8');
    const click = html.match(/id="scroll-anchor"[^>]*onclick="([^"]+)"/);
    assert.ok(click, 'Arrow must have a click handler');
    s.update();
    assert.equal(s.hidden(), false);
    s.run(click[1]);
    assert.equal(s.timeline.scrollTop, 1500);
    assert.equal(s.hidden(), true);
    s.state.autoScroll = false;
    s.timeline.scrollTop = 0;
    s.update();
    assert.equal(s.badge.textContent, 0);
    assert.equal(s.badge.style.display, 'none');
    s.timeline.scrollTop = 1500;
    s.events.scroll();
    assert.equal(s.state.autoScroll, true);
});
