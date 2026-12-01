import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AppStore, compareMessageIds } from '../static/core/store.js';
import { buildWebSocketURL, WsClient } from '../static/core/ws-client.js';

test('store reconciles snapshots and replayed messages by numeric ID', () => {
    const store = new AppStore();
    const snapshots = [];
    const unsubscribe = store.subscribe('messages', (records) => snapshots.push(records));
    store.replace('messages', [{ id: 10 }, { id: 2 }, { id: '10', text: 'history' }]);
    store.upsert('messages', [{ id: 10, text: 'live' }, { id: 3 }]);
    assert.deepEqual(store.snapshot('messages', compareMessageIds), [
        { id: 2 }, { id: 3 }, { id: 10, text: 'live' },
    ]);
    store.remove('messages', '3');
    unsubscribe();
    store.replace('messages', [{ id: 20 }]);
    assert.equal(snapshots.length, 3);
    assert.deepEqual(snapshots[0], [{ id: '10', text: 'history' }, { id: 2 }]);
    assert.deepEqual(store.snapshot('messages'), [{ id: 20 }]);
});

test('store isolates topics and leaves records intact after an invalid batch', () => {
    const store = new AppStore();
    store.replace('channels', ['general']);
    store.replace('jobs', [{ id: 1 }]);
    store.replace('presence', [{ identity: 'agent-1', name: 'before' }]);
    store.upsert('presence', [{ identity: 'agent-1', name: 'after' }]);
    assert.throws(() => store.upsert('jobs', [{ id: 2 }, {}]), TypeError);
    assert.deepEqual(store.snapshot('jobs'), [{ id: 1 }]);
    assert.deepEqual(store.snapshot('channels'), ['general']);
    assert.deepEqual(store.snapshot('presence'), [{ identity: 'agent-1', name: 'after' }]);
});

const location = new URL('http://localhost:8338/channel/example');

test('socket URL uses the page scheme, host, and port and encodes the token', () => {
    assert.equal(buildWebSocketURL(location, { token: 'a&b+#' }), 'ws://localhost:8338/ws?token=a%26b%2B%23');
    assert.equal(buildWebSocketURL(new URL('https://chat.example.test/ui')), 'wss://chat.example.test/ws');
    assert.throws(() => buildWebSocketURL(location, { path: '//other.example.test/ws' }), TypeError);
});

function socketFixture(callbacks = {}) {
    const pending = new Map();
    const sockets = [];
    const client = new WsClient({
        location,
        createSocket() {
            const socket = {
                readyState: 0,
                send(data) { this.sent = data; },
                close() { this.readyState = 3; },
            };
            sockets.push(socket);
            return socket;
        },
        setTimer(fn, delay) {
            const handle = Symbol();
            pending.set(handle, { fn, delay });
            return handle;
        },
        clearTimer: (handle) => pending.delete(handle),
        retryMin: 10,
        retryMax: 25,
        ...callbacks,
    });
    function advance(delay) {
        const [[handle, timer]] = pending;
        assert.equal(pending.size, 1);
        assert.equal(timer.delay, delay);
        pending.delete(handle);
        timer.fn();
    }
    return { client, sockets, pending, advance };
}

test('socket retries with bounded backoff and supplies a reconciliation hook before replay', () => {
    const events = [];
    const { client, sockets, advance } = socketFixture({
        onOpen: ({ reconnect }) => events.push(reconnect),
        onMessage: (data) => events.push(data),
    });
    client.start();
    client.start();
    assert.equal(sockets.length, 1);
    assert.equal(client.send('not sent'), false);
    sockets[0].readyState = 1;
    sockets[0].onopen();
    assert.equal(client.send('outbound'), true);
    assert.equal(sockets[0].sent, 'outbound');
    const lateMessage = sockets[0].onmessage;
    sockets[0].onclose({ code: 1006 });
    lateMessage({ data: 'stale' });
    advance(10);
    sockets[1].onclose({ code: 1006 });
    advance(20);
    sockets[2].onclose({ code: 1006 });
    advance(25);
    sockets[3].onopen();
    sockets[3].onmessage({ data: 'history' });
    assert.deepEqual(events, [false, true, 'history']);
    sockets[3].onclose({ code: 1006 });
    advance(10);
    client.stop();
    assert.equal(sockets[4].readyState, 3);
});

test('socket cancels scheduled retries on stop and surfaces expired sessions', () => {
    const closed = [];
    const { client, sockets, pending } = socketFixture({ onClose: ({ code }) => closed.push(code) });
    client.start();
    sockets[0].onclose({ code: 1006 });
    assert.equal(pending.size, 1);
    client.stop();
    assert.equal(pending.size, 0);
    client.start();
    sockets[1].onclose({ code: 4003 });
    assert.deepEqual(closed, [1006, 4003]);
    assert.equal(pending.size, 0);
});
