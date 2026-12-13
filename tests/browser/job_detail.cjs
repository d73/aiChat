const { test } = require('node:test');
const assert = require('node:assert/strict');

test('Job scroll keeps a reading anchor after content grows and forgets removed threads', async t => {
    const { createJobScroll } = await import('../../static/jobs/scroll.js');
    const observers = [];
    const listeners = {};
    let nextFrame = 0;
    let messageTop = 140;
    const viewport = {
        clientHeight: 100,
        scrollHeight: 500,
        scrollTop: 148,
        addEventListener(name, callback) { listeners[name] = callback; },
        getBoundingClientRect: () => ({ top: 0 }),
    };
    const message = {
        dataset: { msgId: '20' },
        getBoundingClientRect: () => ({ top: messageTop - viewport.scrollTop, bottom: messageTop + 30 - viewport.scrollTop }),
    };
    const content = {
        children: [message],
        querySelector: selector => selector.includes('[data-msg-id="20"]') ? message : null,
    };
    global.requestAnimationFrame = () => ++nextFrame;
    global.cancelAnimationFrame = () => {};
    global.CSS = { escape: String };
    const badge = { textContent: '' };
    const jumpButton = {
        addEventListener() {},
        classList: { toggle() {} },
        querySelector: () => badge,
    };
    const status = { textContent: '' };
    global.document = {
        getElementById: id => ({
            'jobs-conv-messages': viewport,
            'jobs-conv-message-content': content,
            'job-scroll-anchor': jumpButton,
            'job-unread-message-status': status,
        })[id],
        querySelector: () => null,
    };
    global.ResizeObserver = class {
        constructor(callback) { observers.push(callback); }
        observe() {}
    };
    t.after(() => {
        delete global.requestAnimationFrame;
        delete global.cancelAnimationFrame;
        delete global.CSS;
        delete global.document;
        delete global.ResizeObserver;
    });

    const scroll = createJobScroll();
    scroll.init();
    scroll.apply(viewport, { top: 148, pinned: false });
    assert.equal(scroll.current.anchorId, '20');
    assert.equal(scroll.current.offset, -8);

    messageTop += 80;
    viewport.scrollHeight += 80;
    viewport.scrollTop += 10; // A layout adjustment before the observer runs, with no user input.
    listeners.scroll();
    observers[0]();
    assert.equal(viewport.scrollTop, 228);
    assert.equal(scroll.current.offset, -8);

    scroll.save(42);
    scroll.restore(viewport, 42, true);
    assert.equal(viewport.scrollTop, 228);
    scroll.save(42);
    scroll.retain(new Set([43]));
    scroll.restore(viewport, 42, true);
    assert.equal(viewport.scrollTop, 0);

    viewport.scrollTop = 228;
    scroll.captureInput(viewport);
    scroll.save(43);
    scroll.forget(43);
    scroll.restore(viewport, 43, true);
    assert.equal(viewport.scrollTop, 0);

    scroll.apply(viewport, { top: 228, pinned: false });
    listeners.wheel({ deltaY: 10 });
    messageTop += 80;
    viewport.scrollHeight += 80;
    viewport.scrollTop += 10;
    observers[0]();
    assert.equal(viewport.scrollTop, 238);
    assert.equal(scroll.current.offset, 62);
});
