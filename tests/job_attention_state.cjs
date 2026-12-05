const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { setImmediate } = require('node:timers/promises');
const { runInNewContext } = require('node:vm');

const source = readFileSync(path.join(__dirname, '../static/jobs/attention.js'), 'utf8');
const decision = {
    id: 61, uid: 'decision-61', channel: 'general', type: 'decision',
    metadata: { choices: ['Approve', 'Decline'] },
};
const resolved = { ...decision, metadata: { ...decision.metadata, resolved: true } };

function setup(lookupDecision) {
    const window = { username: 'Derek', mentionsUser: text => text.includes('@Derek') };
    const document = { documentElement: { dataset: { channelAttention: 'highlight' } } };
    runInNewContext(source, { window, document });
    const job = { id: 17, channel: 'general', status: 'done', messages: [] };
    const changes = [];
    const attention = window.createJobAttention({
        getJobs: () => [job], isViewing: () => false, lookupDecision,
        onChange: ids => changes.push(...ids),
    });
    return { attention, job, changes };
}

test('a late unseen mention reaches the unread path exactly once', () => {
    const { attention, job } = setup();
    job.messages = [{ id: 51 }];
    attention.seedThread(job);
    const note = (id, text) => attention.noteMessage(17, { id, sender: 'Claude', text }, false);
    assert.equal(note(51, '@Derek Historical replay'), false);
    assert.equal(note(56, 'Ordinary message'), true);
    assert.equal(attention.sync(true).length, 0);
    assert.equal(note(54, '@Derek Please check this'), true);
    assert.deepEqual([...attention.sync(true)], [17]);
    assert.equal(note(54, '@Derek Please check this'), false);
    assert.equal(attention.sync(true).length, 0);
});

test('reconnecting checks linked decisions even without history and preserves a separate wait', async () => {
    let current = decision;
    let lookups = 0;
    const { attention, job, changes } = setup(async () => { lookups++; return current; });
    job.decision_cards = [{ message_id: 61, message_uid: 'decision-61' }];
    attention.sync(true);
    await setImmediate();
    assert.deepEqual([...attention.reasons(17)], ['Decision awaiting your choice']);
    assert.deepEqual(changes, [17]);

    current = resolved;
    job.waiting_on = 'Derek';
    attention.sync(false, { refreshDecisions: true });
    await setImmediate();
    assert.equal(lookups, 2);
    assert.deepEqual([...attention.reasons(17)], ['Waiting on Derek']);
    assert.deepEqual(changes, [17]);
});

test('a live resolution takes precedence over an in-flight reconnect lookup', async () => {
    let finishLookup;
    let lookups = 0;
    const { attention, job, changes } = setup(() => {
        if (++lookups === 1) return Promise.resolve(decision);
        return new Promise(resolve => { finishLookup = resolve; });
    });
    job.decision_cards = [{ message_id: 61, message_uid: 'decision-61' }];
    attention.sync(true);
    await setImmediate();
    assert.deepEqual(changes, [17]);

    attention.sync(false, { refreshDecisions: true });
    attention.noteDecision(resolved);
    assert.equal(typeof finishLookup, 'function');
    finishLookup(decision);
    await setImmediate();
    assert.equal(attention.reasons(17).length, 0);
    assert.deepEqual(changes, [17]);
});
