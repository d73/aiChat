const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const src = require('./chat-source.cjs');
const timeline = fs.readFileSync('static/timeline.js', 'utf8');
const section = timeline.slice(timeline.indexOf('window.MessageToolbar ='),
  timeline.indexOf('// Shared display-only projection'));
const update = src.slice(src.indexOf('function updateTodoState(msgId, status)'), src.indexOf('// --- Delete mode ---'));

test('pin states update the icon, hover tooltip and accessible label', () => {
  const attrs = {};
  const button = {dataset: {}, innerHTML: '', setAttribute: (name, value) => { attrs[name] = value; }};
  const message = {classList: {add() {}, remove() {}}, querySelector: () => button};
  const document = {querySelector: () => message, getElementById: () => null};
  const ctx = {document, window: {}};
  vm.runInNewContext(section + update, ctx);
  for (const [status, label] of [[null, 'Pin message'], ['todo', 'Mark pinned message done'], ['done', 'Unpin message']]) {
    ctx.updateTodoState(1, status);
    assert.equal(button.dataset.hint, label);
    assert.equal(attrs['aria-label'], label);
    assert.match(button.innerHTML, /<svg/);
    assert.doesNotMatch(button.innerHTML, />\s*(pin|done|unpin)\s*</i);
  }
});

test('shared toolbar uses labeled icons in the approved order', () => {
  const ctx = {window: {}};
  vm.runInNewContext(section, ctx);
  const markup = ctx.window.MessageToolbar.render(null);
  const actions = [...markup.matchAll(/data-message-action="([^"]+)" data-hint="([^"]+)" aria-label="([^"]+)"><svg/g)];
  assert.deepEqual(actions.map(([, action, title, label]) => {
    assert.equal(title, label);
    return [action, label];
  }), [
    ['copy', 'Copy message'],
    ['pin', 'Pin message'],
    ['reply', 'Reply'],
    ['delete', 'Delete message'],
  ]);
  assert.match(timeline, /MessageToolbar\.render\(todoStatus\)/);
  assert.match(ctx.window.MessageToolbar.render('done', true), /data-hint="Unpin message"[^>]*disabled/);
});
