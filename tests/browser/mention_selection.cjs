// Run with: node --test tests/browser/mention_selection.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const code = fs.readFileSync(path.join(__dirname, '../../static/composer/mentions.js'), 'utf8').replace('export ', '');

class Element {
    constructor() { this.children = []; this.dataset = {}; this.className = ''; this.style = { setProperty() {} }; this.attrs = {}; }
    set innerHTML(value) { if (!value) this.children = []; }
    appendChild(child) { this.insertBefore(child, null); }
    insertBefore(child, sibling) {
        child.parent = this;
        this.children.splice(sibling ? this.children.indexOf(sibling) : this.children.length, 0, child);
    }
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
    setAttribute(key, value) { this.attrs[key] = value; }
    querySelectorAll(selector) { return this.children.filter(c => c.classList.contains(selector.slice(1))); }
    get classList() {
        return {
            contains: name => this.className.split(' ').includes(name),
            add: name => { if (!this.classList.contains(name)) this.className += ' ' + name; },
            remove: name => { this.className = this.className.split(' ').filter(c => c !== name).join(' '); },
            toggle: (name, on) => { if (on) this.classList.add(name); else this.classList.remove(name); },
        };
    }
}

test('double-click selects only the target, persists per channel, and preserves single-click toggling', () => {
    const container = new Element();
    const storage = new Map();
    const state = { activeChannel: 'one', agentConfigReady: true, colorOverrides: {},
        agentConfig: { agy: { color: 'purple' }, claude: { color: 'orange' }, codex: { color: 'green' },
            pending: { state: 'pending' } } };
    const context = vm.createContext({
        localStorage: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) },
        document: {
            getElementById: id => id === 'mention-toggles' ? container : container.children.find(c => c.id === id),
            createElement: () => new Element(), querySelectorAll: selector => container.querySelectorAll(selector),
        },
    });
    vm.runInContext(code, context);
    const mentions = context.createMentions({
        state, updateSchedulePopoverState() {}, orderedAgentEntries: () => Object.entries(state.agentConfig),
    });
    mentions.buildMentionToggles();
    const button = name => container.children.find(c => c.dataset.agent === name);
    const all = container.children.find(c => c.id === 'mention-all-toggle');
    mentions.updateMentionRoles({
        agy: { mention_role: ['leaders', 'Leaders'] },
        claude: { mention_role: ['leaders', 'Leaders'] },
        codex: { mention_role: ['workers', 'Workers'] },
    });
    assert.deepEqual(container.children.map(c => c.dataset.role || c.textContent),
        ['@all', 'workers', 'leaders', '@agy', '@claude', '@codex']);
    const workers = container.children[1];
    const leaders = container.children[2];
    assert.equal(leaders.dataset.hint, 'Leaders: @agy, @claude');
    assert.equal(workers.dataset.role, 'workers');
    button('agy').onclick();
    assert.equal(leaders.attrs['aria-pressed'], 'false');
    leaders.onclick();
    assert.equal(leaders.attrs['aria-pressed'], 'true');
    assert.equal(workers.attrs['aria-pressed'], 'false');
    leaders.onclick();
    assert.equal(mentions.activeMentions.size, 0);
    all.onclick();
    const target = button('codex');
    // Browsers dispatch two clicks before dblclick.
    target.onclick(); target.onclick(); target.ondblclick();
    assert.deepEqual([...mentions.activeMentions], ['codex']);
    assert.deepEqual(JSON.parse(storage.get('dchatroom-channel-mentions')).one.agents, ['codex']);
    assert.equal(all.attrs['aria-pressed'], 'false');
    assert.equal(leaders.attrs['aria-pressed'], 'false');
    assert.equal(workers.attrs['aria-pressed'], 'true');
    assert.equal(button('agy').classList.contains('active'), false);
    assert.equal(target.classList.contains('active'), true);
    state.activeChannel = 'two';
    mentions.switchChannel('one', 'two');
    assert.equal(mentions.activeMentions.size, 0);
    state.activeChannel = 'one';
    mentions.switchChannel('two', 'one');
    assert.deepEqual([...mentions.activeMentions], ['codex']);
    button('claude').onclick();
    assert.deepEqual([...mentions.activeMentions].sort(), ['claude', 'codex']);
    target.onclick();
    assert.deepEqual([...mentions.activeMentions], ['claude']);
    mentions.updateMentionRoles({
        agy: { mention_role: ['architect', 'Architect'],
            mention_roles: [['architect', 'Architect'], ['leaders', 'Leaders']] },
        claude: { mention_role: ['reviewer', 'Reviewer'],
            mention_roles: [['reviewer', 'Reviewer'], ['leaders', 'Leaders'], ['leaders', 'Leaders']] },
        codex: { mention_role: ['workers', 'Workers'], mention_roles: [] },
        pending: { mention_roles: [['workers', 'Workers']] },
    });
    const roleButton = alias => container.children.find(c => c.dataset.role === alias);
    const groupedLeaders = roleButton('leaders');
    assert.equal(groupedLeaders.dataset.hint, 'Leaders: @agy, @claude');
    assert.deepEqual(container.querySelectorAll('.mention-role-toggle').map(c => c.dataset.role), ['leaders']);
    assert.equal(groupedLeaders.attrs['aria-pressed'], 'false');
    groupedLeaders.onclick();
    assert.deepEqual([...mentions.activeMentions].sort(), ['agy', 'claude']);
    assert.equal(groupedLeaders.attrs['aria-pressed'], 'true');
    button('claude').onclick();
    assert.deepEqual([...mentions.activeMentions], ['agy']);
    assert.equal(groupedLeaders.attrs['aria-pressed'], 'false');

    mentions.updateMentionRoles({});
    assert.equal(container.querySelectorAll('.mention-role-toggle').length, 0);
});
