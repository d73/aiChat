// Each server tick replaces the previous one. Expire locally even if the
// socket disappears before the restart or an operation is cancelled.
(() => {
    const rows = new Map();
    const banner = document.createElement('div');
    banner.id = 'restart-banner';
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-atomic', 'true');
    banner.setAttribute('popover', 'manual');
    banner.hidden = true;
    document.body.append(banner);

    function render() {
        const visible = rows.size > 0;
        banner.hidden = !visible;
        if (!visible) {
            document.body.classList.remove('restart-pending');
            banner.replaceChildren();
            return;
        }
        banner.replaceChildren(...Array.from(rows.values(), item => item.node));
        document.body.classList.add('restart-pending');
        if (banner.showPopover && !banner.matches(':popover-open')) banner.showPopover();
    }

    window.showRestartNotice = ({ seconds, paneId, title }) => {
        if (!Number.isInteger(seconds) || seconds < 1 || seconds > 5 || typeof title !== 'string') return;
        const key = paneId ?? null;
        const previous = rows.get(key);
        clearTimeout(previous?.timer);
        const node = previous?.node ?? document.createElement('div');
        const label = document.createElement('span');
        label.textContent = paneId ? 'Pane “' + title + '”' : title;
        node.replaceChildren(label, ' restarting in ' + seconds + (seconds === 1 ? ' second' : ' seconds'));
        const timer = setTimeout(() => {
            rows.delete(key);
            render();
        }, seconds === 1 ? 1000 : 1600);
        rows.set(key, { node, timer });
        render();
    };
})();
