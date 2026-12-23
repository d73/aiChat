// Optional host integration. Forward only configured shortcuts to the verified local host.
function connectSuite(adapter) {
  if (window.parent === window) return;
  let origin, showing = false;
  function send(action, extra = {}) {
    if (origin) parent.postMessage({suite:'settings-v1', action, ...extra, product:adapter.product},origin);
  }
  let shortcuts = new Set(), taps = [];
  function shortcut(e) {
    if (!origin || !shortcuts.size || !e.isTrusted || e.isComposing) return;
    let key = e.type==='wheel' ? 'Wheel' : e.type==='mousedown' || e.type==='contextmenu' ?
      [null,'Middle-click','Right-click','Mouse 4','Mouse 5'][e.button] :
      e.key==='Escape' ? 'Esc' : e.key===' ' ? 'Space' : e.key.length===1 ? e.key.toUpperCase() : e.key;
    if (!key) return;
    key=[e.ctrlKey && 'Ctrl',e.altKey && 'Alt',e.shiftKey && 'Shift',e.metaKey && 'Meta',key].filter(Boolean).join('+');
    if (key==='Esc' && shortcuts.has('Esc ×5')) {
      if (e.repeat) return;
      const now=performance.now();
      taps=taps.filter(t=>now-t<=2000);
      taps.push(now);
      if (taps.length<5) return;
      key='Esc ×5';
    }
    taps=[];
    if (!shortcuts.has(key)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (!e.repeat && e.type!=='contextmenu') send('shortcut',{key,delta:e.deltaY});
  }
  for (const type of ['keydown','mousedown','contextmenu','wheel'])
    window.addEventListener(type,shortcut,{capture:true,passive:false});
  const volume = document.getElementById('suite-volume');
  volume.addEventListener('change', () => {
    if (volume.validity.valid) send('volume',{percent:volume.valueAsNumber});
    else volume.value = Math.round(window.suiteVolume * 100);
  });
  document.addEventListener('click',event=>{
    if (origin && event.target.closest('[data-theme-packs]')) {
      event.stopImmediatePropagation();
      send('packs');
    }
  },true);
  window.addEventListener('message', event => {
    const msg = event.data;
    if (event.source !== parent || msg?.suite !== 'settings-v1' ||
        !/^http:\/\/(127\.0\.0\.1|localhost|\[::1\]):\d+$/.test(event.origin)) return;
    if (msg.action === 'hello') {
      origin = event.origin;
      if (!msg.side) adapter.connect(()=>send('search'),()=>{
        if (showing) { showing = false; send('closed'); }
      });
      send('ready');
      return;
    }
    if (origin !== event.origin) return;
    if (msg.action === 'typography') send('typography',adapter.typography(msg));
    if (msg.action === 'workspaceHeight' && Number.isSafeInteger(msg.height) && msg.height > 0 && msg.height <= 32768) {
      document.documentElement.style.setProperty('--workspace-height', msg.height + 'px');
    }
    if (msg.action === 'pack') window.suitePacks?.follow(msg.source);
    if (msg.action === 'preferences' || msg.action === 'open') {
      if (Array.isArray(msg.shortcuts)) {
        shortcuts=new Set(msg.shortcuts);
        if (!shortcuts.has('Esc ×5')) taps=[];
        const pair=window.ComposerSettings?.host(msg.composer);
        if (pair) send('composerPair',{pair});
      }
      if (['system','light','dark'].includes(msg.theme) && Number.isFinite(msg.volume) &&
          msg.volume >= 0 && msg.volume <= 1) adapter.preferences(msg.theme,msg.volume);
    }
    if (msg.action === 'open') {
      if (!showing) adapter.open(msg.section);
      showing = true;
      send('shown');
    } else if (msg.action === 'focus-trigger') {
      adapter.focusTrigger();
    } else if (msg.action === 'close' && showing) {
      showing = false;
      adapter.close();
    }
  });
}
(() => {
    let closed;
    const bar = document.getElementById('settings-bar');
    const previous = () => Object.keys(SIDE_PANELS).find(name =>
        !document.getElementById(SIDE_PANELS[name])?.classList.contains('hidden'));
    let restore;
    function finish() {
        if (!bar.classList.contains('suite-panel')) return;
        bar.classList.remove('suite-panel');
        delete bar.dataset.page;
        for (const item of bar.querySelectorAll('details.settings-section')) item.hidden = false;
        bar.querySelector('.side-panel-title').removeAttribute('tabindex');
        bar.querySelector('.side-panel-title').textContent = 'Settings';
        if (previous() === 'settings') setSidePanelOpen(restore && restore !== 'settings' ? restore : 'inbox');
        closed();
    }
    new MutationObserver(() => {
        if (bar.classList.contains('hidden')) finish();
    }).observe(bar,{attributeFilter:['class']});
    // Clicking a non-focusable area can leave focus on the iframe body.
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || event.repeat ||
            !bar.classList.contains('suite-panel') || document.querySelector('dialog[open]')) return;
        event.preventDefault();
        finish();
    });
    connectSuite({
        product: 'aichat',
        connect(search, close) {
            bar.onkeydown = event => {
                if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
                    event.preventDefault();
                    search();
                }
            };
            closed = close;
            // TermGrid now owns the Settings entry point for this workspace.
            const toggle = document.getElementById('settings-toggle');
            toggle.hidden = true;
            toggle.style.display = 'none';
            if (previous() === 'settings' && !bar.classList.contains('suite-panel')) {
                openStoredPanel('inbox');
            }
        },
        preferences(mode,volume) {
            window.suiteTheme = mode === 'system' ? 'auto' : mode;
            window.suiteVolume = volume;
            document.getElementById('suite-volume-row').style.display = '';
            document.getElementById('suite-volume').value = Math.round(volume * 100);
            if (systemTheme) renderTheme();
        },
        typography({font, size, palette, contrast}) {
            const palettes = [...document.querySelectorAll('input[name="theme_palette"]')];
            const contrastInput = document.getElementById('setting-contrast');
            const selected = palettes.find(item => item.value === palette);
            if (selected && !selected.checked) {
                selected.checked = true;
                selected.dispatchEvent(new Event('change'));
            }
            if ([...contrastInput.options].some(option => option.value === contrast)) {
                contrastInput.value = contrast;
                contrastInput.dispatchEvent(new Event('change'));
            }
            const family = document.getElementById('setting-font');
            const input = document.getElementById('setting-font-size');
            if (typeof font === 'string' && [...family.options].some(o=>o.value === font)) {
                family.value = font;
                family.dispatchEvent(new Event('change'));
            }
            if (Number.isInteger(size) && size >= 10 && size <= 32) {
                input.value = size;
                input.dispatchEvent(new Event('input'));
            }
            return {font:family.value, size:currentChatFontSize(input),
                palette:palettes.find(item => item.checked)?.value,
                palettes:palettes.map(item => [item.value, item.value[0].toUpperCase() + item.value.slice(1)]),
                contrast:contrastInput.value,
                contrasts:[...contrastInput.options].map(item => [item.value, item.text]),
                options:[...family.options].map(o=>[o.value,o.text])};
        },
        open(section) {
            restore = previous();
            bar.classList.add('suite-panel');
            bar.querySelector('.side-panel-title').textContent = 'aiChat';
            setSidePanelOpen('settings');
            const key = section === 'palette' ? 'appearance' : section;
            const sections = [...bar.querySelectorAll('details.settings-section')];
            const target = sections.find(item=>item.dataset.section === key);
            if (target) {
                for (const item of sections) item.hidden = item !== target;
                target.open = true;
                bar.dataset.page = key;
                const title = bar.querySelector('.side-panel-title');
                title.textContent = target.querySelector('summary').textContent;
                title.tabIndex = -1;
                bar.scrollTop = 0;
                title.focus({preventScroll:true});
            }
            if (!target) bar.querySelector('summary')?.focus();
        },
        close:finish,
        focusTrigger() {
            if (document.hasFocus()) {
                document.getElementById('input')?.focus({preventScroll:true});
            }
        },
    });
})();
