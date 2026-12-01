const { test } = require('node:test');
const assert = require('node:assert/strict');

test('Job scroll keeps a reading anchor after content grows and forgets removed threads', async t => {
    const { createJobScroll } = await import('../../static/jobs/scroll.js');
    const observers = [];
    let messageTop = 140;
    const viewport = {
        clientHeight: 100,
        scrollHeight: 500,
        scrollTop: 148,
        addEventListener() {},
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
    global.CSS = { escape: String };
    global.document = {
        getElementById: id => id === 'jobs-conv-messages' ? viewport : content,
        querySelector: () => null,
    };
    global.ResizeObserver = class {
        constructor(callback) { observers.push(callback); }
        observe() {}
    };
    t.after(() => {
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
});
