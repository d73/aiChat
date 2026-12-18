// The room owns the stop. This preference only affects the local button.
function installBrake(request, embedded = false) {
  const header = document.querySelector('header');
  const pill = document.createElement('button');
  pill.type = 'button';
  pill.id = 'emergency-stop';
  pill.textContent = 'EMERGENCY STOP';
  const hint = 'Emergency stop all agents (Esc ×5)';
  pill.setAttribute('aria-description', hint);
  pill.dataset.tip = hint;
  const bar = document.createElement('div');
  bar.id = 'emergency-bar';
  bar.hidden = true;
  const status = document.createElement('strong');
  status.setAttribute('role', 'alert');
  const resume = document.createElement('button');
  resume.type = 'button';
  resume.textContent = 'Resume Team';
  bar.append(status, resume);
  header.after(bar);
  header.append(pill);
  const preference = 'showEmergencyStop';
  const checkbox = document.querySelector('#show-emergency-stop');
  function layout() {
    if (pill.hidden) return;
    const box = header.getBoundingClientRect();
    const left = box.left + box.width / 2 - pill.offsetWidth / 2 - 8;
    const right = box.right - (left - box.left);
    const crowded = Array.from(header.children).some(child => {
      if (child === pill || child.matches('.spacer')) return false;
      const rect = child.getBoundingClientRect();
      return rect.width && rect.right > left && rect.left < right;
    });
    header.classList.toggle('brake-row', crowded);
  }
  function preferenceChanged() {
    const visible = localStorage.getItem(preference) !== 'off';
    if (checkbox) checkbox.checked = visible;
    pill.hidden = embedded || !visible || !authorized || stopped;
    if (pill.hidden) header.classList.remove('brake-row');
    else layout();
  }
  if (checkbox) {
    checkbox.closest('.settings-field').hidden = embedded;
    checkbox.onchange = () => {
      localStorage.setItem(preference, checkbox.checked ? 'on' : 'off');
      preferenceChanged();
    };
  }
  let authorized = false, stopped = false, pending = false, tokens = {}, sequence = 0;
  let polling = false;
  const observer = new ResizeObserver(layout);
  for (const item of [header, ...header.children]) observer.observe(item);
  window.addEventListener('storage', preferenceChanged);
  window.addEventListener('brake-preference', preferenceChanged);
  let failure = '';
  async function update(action) {
    if (!action && (pending || polling)) return;
    if (!action) polling = true;
    const order = ++sequence;
    if (action) pending = true;
    resume.disabled = Boolean(action);
    try {
      const result = await request(action, tokens);
      if (sequence !== order) return;
      if (!result?.tokens) return;
      authorized = true;
      tokens = result.tokens;
      stopped = Object.values(tokens).some(Boolean);
      if (action || stopped) failure = '';
      const message = stopped ? 'TEAM STOPPED' : failure;
      if (status.textContent !== message) status.textContent = message;
      resume.hidden = !stopped;
      bar.hidden = embedded || (!stopped && !failure);
    } catch {
      if (order !== sequence) return;
      if (action || stopped) {
        failure = 'Unable to confirm team status. Check the connection and retry.';
        status.textContent = failure;
        bar.hidden = false;
        resume.hidden = !stopped;
      }
    } finally {
      if (!action) polling = false;
      if (sequence === order) {
        pending = false;
        resume.disabled = false;
        preferenceChanged();
      }
    }
  }
  pill.onclick = () => { if (!pending) update('stop'); };
  resume.onclick = () => update('resume');
  let taps = [];
  window.addEventListener('keydown', event => {
    if (!event.isTrusted || event.repeat || event.isComposing) return;
    if (event.key !== 'Escape' || event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) {
      taps = [];
      return;
    }
    const now = performance.now();
    taps = taps.filter(time => now - time <= 2000);
    taps.push(now);
    if (taps.length === 5) {
      taps = [];
      event.preventDefault();
      event.stopImmediatePropagation();
      update('stop');
    }
  }, true);
  preferenceChanged();
  update();
  setInterval(() => { if (!document.hidden && !pending) update(); }, 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) update(); });
}

installBrake(async (action, tokens) => {
  const response = await fetch('/api/emergency', {
    method: action ? 'POST' : 'GET',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN || window.__SESSION_TOKEN__ || '' },
    body: action ? JSON.stringify({ action, tokens }) : undefined,
    signal: AbortSignal.timeout(5000),
  });
  if (!response.ok) throw new Error('Emergency request failed');
  return response.json();
}, window.top !== window.self);
