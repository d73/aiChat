const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const presence = fs.readFileSync('static/presence-ui.js', 'utf8');
const part = fs.readFileSync('static/composer/menus.js', 'utf8').replaceAll('export ', '');
function setup(text, colorOverrides) {
  let keydown, scrolled = [];
  const input = {value:text, selectionStart:text.length, style:{}, scrollHeight:0, setAttribute(){}, removeAttribute(){}, addEventListener(type, fn) {if(type === 'keydown') keydown=fn;}, focus(){}, setSelectionRange(a){this.selectionStart=a;}};
  const menu = {children:[], classList:{add(){},remove(){}}, set innerHTML(v){this.children=[];}, appendChild(row){this.children.push(row);}, querySelectorAll(){return this.children;}};
  const document = {getElementById(id){return id === 'input' ? input : menu;},createElement(){return {dataset:{},setAttribute(){},classList:{toggle(){}},addEventListener(){},scrollIntoView(opts){scrolled.push(opts.block);}};}, querySelector(){return {classList:{toggle(){}}};}};
  const ctx = vm.createContext({ document, window: {} });
  vm.runInContext(presence, ctx);
  vm.runInContext(part, ctx);
  const state = { colorOverrides, agentConfig: { c10: {}, zeta: { color: '#111111' }, c2: {}, agy: { color: '#222222' }, c1: {}, pending: { state: 'pending' } } };
  const { orderedAgentEntries } = ctx.window.createPresenceUi({ readAgents: () => state.agentConfig });
  const menus = ctx.createMenus({
    state, orderedAgentEntries,
    escapeHtml: String, restartVoiceAfterEdit() {}, rememberMention() {},
    sendMessage() { assert.fail('mention selection must not send'); },
  });
  keydown = menus.handleMenuKey;
  menus.updateMentionMenu();
  return {ctx,input,menu,scrolled, key(key){let prevented=false;keydown({key,shiftKey:false,preventDefault(){prevented=true;}});return prevented;}};
}
test('summary autocomplete sorts, scrolls and selects without sending',()=>{
  const s=setup('/summary @');
  assert.deepEqual(s.menu.children.map(r=>r.dataset.name),['all','agy','c1','c2','c10','zeta']);
  assert.equal(s.key('ArrowDown'),true);assert.equal(s.key('ArrowDown'),true);assert.deepEqual(s.scrolled,['nearest','nearest']);
  assert.equal(s.key('Enter'),true);assert.equal(s.input.value,'/summary @c1 ');
});
test('selecting all displays the short label and inserts the broadcast mention', () => {
  const s = setup('hello @al');
  assert.equal(s.menu.children.length, 1);
  assert.match(s.menu.children[0].innerHTML, /class="mention-name">all<\/span>/);
  assert.equal(s.key('Enter'), true);
  assert.equal(s.input.value, 'hello @all ');
});
test('escape cancels and ordinary mentions use the same sorted menu',()=>{
  const s=setup('hello @');assert.equal(s.menu.children[0].dataset.name,'all');
  assert.equal(s.key('ArrowUp'),true);assert.equal(s.key('Escape'),true);assert.equal(s.input.value,'hello @');
});

test('agent dots use the same colour override as the agent pills', () => {
  const s = setup('hello @', { zeta: '#abcdef' });
  const dot = name => s.menu.children.find(r => r.dataset.name === name).innerHTML;
  assert.match(dot('zeta'), /background: #abcdef/);
  assert.match(dot('agy'), /background: #222222/);
});
