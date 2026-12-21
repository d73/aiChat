// Optional host integration. Only presentation preferences and navigation cross origins.
function connectSuite(adapter) {
  if (window.parent === window) return;
  let origin, showing = false;
  function send(action) {
    if (origin) parent.postMessage({suite:'settings-v1', action, product:adapter.product},origin);
  }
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
      adapter.connect(()=>send('request'),()=>{
        if (showing) { showing = false; send('closed'); }
      });
      send('ready');
      return;
    }
    if (origin !== event.origin) return;
    if (msg.action === 'pack') window.suitePacks?.follow(msg.source);
    if (msg.action === 'preferences' || msg.action === 'open') {
      if (['system','light','dark'].includes(msg.theme) && Number.isFinite(msg.volume) &&
          msg.volume >= 0 && msg.volume <= 1) adapter.preferences(msg.theme,msg.volume);
    }
    if (msg.action === 'open') {
      if (!showing) adapter.open();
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
    let request, closed;
    const bar = document.getElementById('settings-bar');
    const previous = () => Object.keys(SIDE_PANELS).find(name =>
        !document.getElementById(SIDE_PANELS[name])?.classList.contains('hidden'));
    let restore;
    function finish() {
        if (!bar.classList.contains('suite-panel')) return;
        bar.classList.remove('suite-panel');
        bar.querySelector('.side-panel-title').textContent = 'Settings';
        setSidePanelOpen('settings', false);
        if (!previous() && restore && restore !== 'settings') setSidePanelOpen(restore,true);
        closed();
    }
    new MutationObserver(() => {
        if (bar.classList.contains('hidden')) finish();
    }).observe(bar,{attributeFilter:['class']});
    document.addEventListener('click',event=>{
        if (!request || !event.target.closest('#settings-toggle,#room-menu-settings')) return;
        event.stopImmediatePropagation();
        if (bar.classList.contains('suite-panel')) closeSidePanel('settings');
        else request();
    },true);
    bar.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing ||
            !bar.classList.contains('suite-panel')) return;
        event.preventDefault();
        closeSidePanel('settings');
    });
    connectSuite({
    product: 'aichat',
        connect(open,close) { request = open; closed = close; },
        preferences(mode,volume) {
            window.suiteTheme = mode === 'system' ? 'auto' : mode;
            window.suiteVolume = volume;
            if (systemTheme) renderTheme();
        },
        open() {
            restore = previous();
            bar.classList.add('suite-panel');
            bar.querySelector('.side-panel-title').textContent = 'aiChat';
            setSidePanelOpen('settings',true);
            bar.querySelector('summary')?.focus();
        },
        close:finish,
        focusTrigger() {
            if (document.hasFocus()) {
                const toggle = document.getElementById('settings-toggle');
                const target = toggle.hasAttribute('data-hidden-control') ? document.getElementById('room-menu-button') : toggle;
                target?.focus({preventScroll:true});
            }
        },
    });
})();
