const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../static/chat.js'), 'utf8').replace(/\r\n/g, '\n');

function makeTimeline() {
    const shown = new Map();
    const sockets = [];
    const tasks = [];
    const retry = [];
    const announcements = [];
    const deliveryLoads = [];
    const connectionStatus = { set textContent(value) { announcements.push(value); } };
    const container = {
        replaceChildren() { shown.clear(); },
        appendChild(fragment) {
            for (const message of fragment.messages) shown.set(message.id, message.text);
        },
    };
    const context = vm.createContext({
        console: { log() {} },
        location: { protocol: 'http:', host: 'chat.test' },
        SESSION_TOKEN: 'fixture',
        document: {
            createDocumentFragment: () => ({ messages: [], querySelectorAll: () => [] }),
            getElementById: (id) => ({ messages: container, 'connection-status': connectionStatus })[id],
        },
        appendMessage(message, { container: fragment }) {
            if (!shown.has(message.id)) fragment.messages.push(message);
        },
        resetEarlierHistory() {}, setHistoryIndicator() {}, updateEarlierHistoryControl() {},
        dayFloatRefresh() {}, scrollToBottom() {}, clearTimeout() {},
        WebSocket: class { constructor() { sockets.push(this); } },
        historyTasks: { port2: { postMessage: (generation) => tasks.push(generation) } },
        setTimeout: (callback) => { retry.push(callback); },
        window: { DecisionMailIndicators: { load: (token) => deliveryLoads.push(token) } },
        autoScroll: false,
        historyGeneration: 0, historyNeedsReset: false,
        historyLoading: false, historyScheduled: false, historyReceived: false,
        pendingHistory: [], pendingLiveEvents: [], earlierHistory: {},
        lastMessageDate: null, lastMessageDates: {},
        ws: null, reconnectTimer: null, reconnecting: false, soundEnabled: false,
        pendingAppearanceSettings: new Map(),
    });
    for (const name of ['scheduleHistoryRender', 'renderHistoryBatch', 'handleServerEvent', 'setReconnecting', 'connectWebSocket']) {
        const fn = source.match(new RegExp(`^function ${name}\\([\\s\\S]*?\\n}\\n`, 'm'));
        assert.ok(fn, `${name} is present`);
        vm.runInContext(fn[0], context);
    }
    context.connectWebSocket();
    return {
        shown, sockets, announcements, deliveryLoads,
        reconnect() {
            sockets.at(-1).onclose({ code: 1006 });
            retry.shift()();
        },
        send(event, socket = sockets.at(-1)) {
            socket.onmessage({ data: JSON.stringify(event) });
        },
        render() {
            while (tasks.length) {
                if (tasks.shift() === context.historyGeneration) context.renderHistoryBatch();
            }
        },
    };
}

test('reconnect replaces stale messages with the server snapshot', () => {
    const timeline = makeTimeline();
    timeline.send({ type: 'history', messages: [{ id: 1, text: 'old edit' }, { id: 2, text: 'deleted while offline' }] });
    timeline.send({ type: 'history_complete', has_more: {} });
    timeline.render();

    timeline.reconnect();
    assert.deepEqual([...timeline.shown], [[1, 'old edit'], [2, 'deleted while offline']]);
    timeline.send({ type: 'history', messages: [{ id: 5, text: 'abandoned socket' }] }, timeline.sockets[0]);
    timeline.send({ type: 'history', messages: [{ id: 1, text: 'edited' }] });
    timeline.render();
    timeline.send({ type: 'history', messages: [{ id: 3, text: 'new' }] });
    timeline.send({ type: 'history_complete', has_more: {} });
    timeline.render();

    assert.deepEqual([...timeline.shown], [[1, 'edited'], [3, 'new']]);

    timeline.reconnect();
    timeline.send({ type: 'history_complete', has_more: {} });
    timeline.render();
    assert.equal(timeline.shown.size, 0);
});

test('connection announcements follow transitions once across failed retries', () => {
    const timeline = makeTimeline();
    timeline.sockets[0].onopen();
    assert.deepEqual(timeline.announcements, []);
    timeline.reconnect();
    timeline.reconnect();
    assert.deepEqual(timeline.announcements, ['Reconnecting to dChatroom\u2026']);
    timeline.sockets[0].onopen();
    assert.deepEqual(timeline.deliveryLoads, ['fixture']);
    timeline.sockets.at(-1).onopen();
    assert.deepEqual(timeline.deliveryLoads, ['fixture', 'fixture']);
    timeline.sockets.at(-1).onopen();
    assert.deepEqual(timeline.announcements, ['Reconnecting to dChatroom\u2026', 'Reconnected to dChatroom.']);
});
