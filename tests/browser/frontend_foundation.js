import { Component } from '../../static/core/component.js';
import { renderMarkdown, renderText, createIcon } from '../../static/core/safe-render.js';
import { AppStore } from '../../static/core/store.js';

function check(condition, message) {
    if (!condition) throw new Error(message);
}

const cases = {
    'mount, teardown and remount'() {
        const store = new AppStore();
        const container = document.createElement('div');
        let calls = 0;
        const count = () => calls++;
        class Widget extends Component {
            onMount(node) {
                this.listen(node, 'click', count, { capture: true });
                this.subscribe(store, 'channels', count);
            }
        }
        const widget = new Widget();
        for (let cycle = 1; cycle <= 2; cycle++) {
            widget.mount(container);
            container.click();
            store.emit('channels');
            widget.destroy();
            widget.destroy();
            container.click();
            store.emit('channels');
            check(calls === cycle * 2, 'listener or subscription outlived destroy');
        }
    },
    'failed mount releases registered callbacks'() {
        const node = document.createElement('button');
        let calls = 0;
        class Broken extends Component {
            onMount(container) {
                this.listen(container, 'click', () => calls++);
                throw new Error('initialization failed');
            }
        }
        const widget = new Broken();
        let failure;
        try {
            widget.mount(node);
        } catch (error) {
            failure = error;
        }
        node.click();
        check(failure?.message === 'initialization failed', 'missed original mount failure');
        check(widget.container === null && calls === 0, 'failed mount left callbacks active');
    },
    'safe Markdown and text rendering'() {
        const node = document.createElement('div');
        node.append(renderMarkdown([
            '**bold** & \x60a & b\x60',
            'Raw: <img src="/marker.png"> <script>marker</script>',
            '[safe](/static/?one=1&two=2) [unsafe](data:text/plain,blocked)',
            '![image label](/marker.png)',
        ].join('\n')));
        check(node.querySelector('strong')?.textContent === 'bold', 'missing Markdown styling');
        check(node.querySelector('code')?.textContent === 'a & b', 'code lost literal characters');
        check(node.textContent.includes('<script>marker</script>'), 'raw HTML was not displayed as text');
        check(node.querySelector('img')?.alt === 'image label', 'missing Markdown image alternative text');
        check(node.querySelectorAll('a[href]').length === 1, 'unsafe link was allowed');
        check(new URL(node.querySelector('a').href).searchParams.get('two') === '2', 'link lost query parameters');
        check(!node.querySelector('script') && node.querySelectorAll('img').length === 1, 'raw markup became DOM elements');
        check(renderText('<b>text</b>').nodeValue === '<b>text</b>', 'text helper changed input');
        check(renderMarkdown('**fallback**', { lexer: null }).textContent === '**fallback**', 'missing text fallback');
    },
    'labeled SVG and decorative SVG'() {
        const icon = createIcon('M2 2 L4 4', { label: 'Open', tooltip: 'Open settings' });
        check(icon.namespaceURI === 'http://www.w3.org/2000/svg', 'incorrect SVG namespace');
        check(icon.querySelector('path').getAttribute('d') === 'M2 2 L4 4', 'wrong icon path');
        check(icon.getAttribute('aria-label') === 'Open' && icon.dataset.tooltip === 'Open settings',
            'missing accessible name or tooltip');
        check(createIcon('M2 2').getAttribute('aria-hidden') === 'true', 'decorative SVG surfaced to assistive tech');
    },
    'day and night themes use the shared token values'() {
        const root = document.documentElement;
        const token = (name) => getComputedStyle(root).getPropertyValue(name).trim();
        for (const [theme, background] of [['day', '#f4f6fa'], ['light', '#f4f6fa'], ['night', '#111827'], ['dark', '#111827']]) {
            root.dataset.theme = theme;
            check(token('--bg') === background, 'missing palette for ' + theme);
            check(token('--radius-panel') === '12px', 'missing panel radius');
            check(Number(token('--z-tooltip')) > Number(token('--z-dialog')), 'invalid layer order');
        }
    },
};

const result = document.getElementById('result');
try {
    for (const [name, run] of Object.entries(cases)) {
        try {
            run();
        } catch (error) {
            throw new Error(name + ': ' + error.message);
        }
    }
    result.textContent = 'PASS ' + Object.keys(cases).length + ' headless checks';
} catch (error) {
    result.textContent = 'FAIL ' + error.message;
}
