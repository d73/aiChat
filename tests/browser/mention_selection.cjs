const { test } = require('node:test');
const assert = require('node:assert/strict');
const { draftRecipients, editRecipients, replyRecipients } = require('../../static/composer/mentions.js');

test('selection adds only missing full names and ignores code', () => {
    const changes = new Map([['a1', true], ['a2', true]]);
    const text = editRecipients('@a10 @A2 review `@a1`', changes);
    assert.equal(text, '@a1 @a10 @A2 review `@a1`');
    assert.equal(editRecipients(text, changes), text);
    assert.deepEqual([...draftRecipients(text).targets], ['a1', 'a10', 'a2']);
    assert.equal(draftRecipients(text).prompt, 'review `@a1`');
});

test('clearing a group leaves other recipients and ordinary text intact', () => {
    const text = editRecipients('@A1 @a10 check @a1 and `@a1`', new Map([['a1', false]]));
    assert.equal(text, '@a10 check and `@a1`');
    assert.deepEqual([...draftRecipients(text).targets], ['a10']);
});

test('reply starts with just the sender once', () => {
    const changes = replyRecipients({ a1: {}, a2: {} }, 'a2');
    assert.equal(editRecipients('@all @a1 @a2 @a2 hello', changes), '@a2 hello');
    assert.equal(editRecipients('hello', changes), '@a2 hello');
});
