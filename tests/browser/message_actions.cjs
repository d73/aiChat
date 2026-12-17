const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const timeline = fs.readFileSync('static/timeline.js', 'utf8');
const section = timeline.slice(timeline.indexOf('window.MessageToolbar ='),
  timeline.indexOf('// Shared display-only projection'));

test('shared toolbar uses labeled icons in the approved order', () => {
  const ctx = {window: {}};
  vm.runInNewContext(section, ctx);
  const markup = ctx.window.MessageToolbar.render();
  const actions = [...markup.matchAll(/data-message-action="([^"]+)" data-hint="([^"]+)" aria-label="([^"]+)"><svg/g)];
  assert.deepEqual(actions.map(([, action, title, label]) => {
    assert.equal(title, label);
    return [action, label];
  }), [
    ['copy', 'Copy message'],
    ['reply', 'Reply'],
    ['delete', 'Delete message'],
  ]);
  assert.match(timeline, /MessageToolbar\.render\(\)/);
});
