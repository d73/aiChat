/**
 * core.js -- EventHub for aiChat
 *
 * Tiny pub/sub hub. WebSocket events are emitted here so modules can
 * subscribe without touching the legacy switch statement in chat.js.
 *
 * Usage:
 *   Hub.on('session', (data) => { ... });
 *   Hub.emit('session', { action: 'create', data: session });
 *   Hub.off('session', handler);
 */

const Hub = (() => {
    const _listeners = {};

    function on(type, fn) {
        if (!_listeners[type]) _listeners[type] = [];
        _listeners[type].push(fn);
    }

    function off(type, fn) {
        const list = _listeners[type];
        if (!list) return;
        const idx = list.indexOf(fn);
        if (idx !== -1) list.splice(idx, 1);
    }

    function emit(type, data) {
        const list = _listeners[type];
        if (!list) return;
        for (const fn of list) {
            try {
                fn(data);
            } catch (e) {
                console.error(`[Hub] Error in listener for "${type}":`, e);
            }
        }
    }

    return { on, off, emit };
})();

// Make Hub available globally during the transition period.
// Once all modules use ES imports, this can be removed.
window.Hub = Hub;

// Keep an in-progress form, its focused field and caret across a list re-render.
window.PreservedForm = {
    detach(form) {
        if (!form) return null;
        const focused = document.activeElement;
        const field = focused && form.contains(focused)
            ? focused.tagName.toLowerCase() + (focused.className ? '.' + focused.className.split(' ')[0] : '')
            : null;
        const saved = { form, field, start: field ? focused.selectionStart || 0 : 0, end: field ? focused.selectionEnd || 0 : 0 };
        form.parentNode.removeChild(form);
        return saved;
    },
    restore(saved, list, beforeFocus) {
        if (!saved) return;
        list.prepend(saved.form);
        beforeFocus?.(saved.form);
        const field = saved.field && saved.form.querySelector(saved.field);
        if (field) {
            field.focus();
            try { field.setSelectionRange(saved.start, saved.end); } catch {}
        }
    },
};

// All hover and keyboard hints share one delay and one lifetime. A custom
// renderer can retain panel-specific positioning and return its own cleanup.
window.Hints = (() => {
    const renderers = new WeakMap();
    const selector = '[data-hint], [data-wait-tooltip], [data-mention-tooltip], .message-header-overflow, .sidebar-job-open';
    let anchor, tip, timer, leaveTimer, cleanup;
    let keyboard = false;
    const observer = new MutationObserver(() => {
        if (!anchor?.isConnected || !anchor.getClientRects().length) dismiss();
    });

    function dismiss() {
        clearTimeout(timer);
        clearTimeout(leaveTimer);
        observer.disconnect();
        cleanup?.();
        cleanup = tip = anchor = null;
    }

    function render(el) {
        if (el.matches('.message-header-overflow')) {
            const node = el.querySelector('.message-header-tooltip');
            node.classList.add('hint-visible');
            cleanup = () => node.classList.remove('hint-visible');
            return node;
        }
        const label = el.querySelector('.sidebar-job-title') || el;
        const text = el.dataset.waitTooltip ?? el.dataset.mentionTooltip ?? el.dataset.hint ?? label.textContent;
        if (!text || (text.trim() === label.textContent.trim() && label.scrollWidth <= label.clientWidth)) return;
        const node = document.createElement('div');
        node.className = 'app-hint';
        node.setAttribute('role', 'tooltip');
        node.textContent = text;
        document.body.append(node);
        const {left, bottom, top} = el.getBoundingClientRect();
        node.style.left = Math.max(6, Math.min(left, innerWidth - node.offsetWidth - 6)) + 'px';
        node.style.top = Math.max(6, bottom + node.offsetHeight + 10 < innerHeight
            ? bottom + 4 : top - node.offsetHeight - 4) + 'px';
        cleanup = () => node.remove();
        return node;
    }

    function enter(event) {
        if (event.pointerType === 'touch') return;
        if (event.type === 'focusin') keyboard = true;
        if (event.type === 'pointerover' && keyboard) return;
        if (tip?.contains(event.target)) {
            clearTimeout(leaveTimer);
            return;
        }
        let el = event.target;
        while (el && !renderers.has(el) && !el.matches(selector)) el = el.parentElement;
        clearTimeout(leaveTimer);
        if (el === anchor) return;
        dismiss();
        if (!el) return;
        anchor = el;
        timer = setTimeout(() => {
            if (!el.isConnected || !el.getClientRects().length) return dismiss();
            const custom = renderers.get(el)?.();
            if (custom) {
                tip = custom.node;
                cleanup = custom.hide;
            } else if (el.matches(selector)) tip = render(el);
            if (!tip) return dismiss();
            observer.observe(document.body, {childList: true, subtree: true});
        }, 500);
    }

    function leave(event) {
        if (keyboard && event.type === 'pointerout') return;
        if (!anchor || (!anchor.contains(event.target) && !tip?.contains(event.target))) return;
        if (anchor.contains(event.relatedTarget) || tip?.contains(event.relatedTarget)) return;
        if (event.type === 'focusout' || !tip) return dismiss();
        leaveTimer = setTimeout(dismiss, 100);
    }

    // Scrolling a focused element into view generates pointer transitions
    // under a stationary mouse. Wait for real motion before switching input.
    document.addEventListener('pointermove', event => {
        if (!keyboard) return;
        keyboard = false;
        enter(event);
    }, true);
    document.addEventListener('pointerover', enter, true);
    document.addEventListener('pointerout', leave, true);
    document.addEventListener('focusin', enter, true);
    document.addEventListener('focusout', leave, true);
    document.addEventListener('click', dismiss, true);
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !anchor) return;
        if (tip?.matches('.job-card-tooltip')) event.stopPropagation();
        dismiss();
    }, true);
    window.addEventListener('blur', dismiss);
    window.addEventListener('resize', dismiss);
    document.addEventListener('scroll', () => { if (tip) dismiss(); }, true);
    return { register: (el, show) => renderers.set(el, show) };
})();
