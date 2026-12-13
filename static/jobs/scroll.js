const JOB_BOTTOM_THRESHOLD = 32;
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ']);

// Keep an anchor per thread and track the viewport currently being read.
export function createJobScroll() {
    const jobScrollPositions = new Map();
    let visibleJobScroll = null;
    let scrollInputFrame = null;
    let jobUnreadCount = 0;

    function readJobScroll(viewport) {
        const top = viewport.getBoundingClientRect().top;
        const height = viewport.clientHeight;
        const bottom = top + height;
        const anchor = Array.from(document.getElementById('jobs-conv-message-content').children).find(message => {
            if (!message.dataset.msgId || message.dataset.removing === '1') return false;
            const rect = message.getBoundingClientRect();
            return rect.bottom > top && rect.top < bottom;
        });
        return {
            top: viewport.scrollTop,
            maxTop: viewport.scrollHeight - height,
            height,
            pinned: isJobNearBottom(viewport),
            anchorId: anchor?.dataset.msgId,
            offset: anchor ? anchor.getBoundingClientRect().top - top : 0,
        };
    }

    function remainingBelow(viewport) {
        return viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop;
    }

    function isJobNearBottom(viewport) {
        return remainingBelow(viewport) <= JOB_BOTTOM_THRESHOLD;
    }

    function renderJobJump(viewport) {
        const button = document.getElementById('job-scroll-anchor');
        const remaining = remainingBelow(viewport);
        if (!visibleJobScroll || visibleJobScroll.pinned || remaining <= JOB_BOTTOM_THRESHOLD) {
            jobUnreadCount = 0;
        }

        const show = Boolean(visibleJobScroll && !visibleJobScroll.pinned
            && viewport.clientHeight && remaining > viewport.clientHeight);
        if (!show && document.activeElement === button) viewport.focus({ preventScroll: true });
        button.classList.toggle('hidden', !show);

        const badge = button.querySelector('.unread-badge');
        badge.hidden = jobUnreadCount === 0;
        const count = jobUnreadCount ? String(jobUnreadCount) : '';
        if (badge.textContent !== count) badge.textContent = count;

        const status = document.getElementById('job-unread-message-status');
        const announcement = jobUnreadCount === 0 ? ''
            : jobUnreadCount + (jobUnreadCount === 1 ? ' unread message' : ' unread messages');
        if (status.textContent !== announcement) status.textContent = announcement;
    }

    function clearScrollIntent() {
        if (scrollInputFrame !== null) cancelAnimationFrame(scrollInputFrame);
        scrollInputFrame = null;
    }

    function noteScrollIntent() {
        clearScrollIntent();
        // Native input can move the viewport on the next frame, after a resize has been queued.
        scrollInputFrame = requestAnimationFrame(() => {
            scrollInputFrame = requestAnimationFrame(() => { scrollInputFrame = null; });
        });
    }

    function sameScrollExtent(viewport, position) {
        return viewport.clientHeight === position.height
            && viewport.scrollHeight - viewport.clientHeight === position.maxTop;
    }

    function readJobScrollInput(viewport) {
        if (!visibleJobScroll || !viewport.clientHeight) return;
        const maxTop = viewport.scrollHeight - viewport.clientHeight;
        if (viewport.scrollTop === Math.min(visibleJobScroll.top, maxTop)) return;
        // A layout change can move the viewport before either observer or scroll listener runs.
        if (scrollInputFrame === null && !sameScrollExtent(viewport, visibleJobScroll)) return;
        visibleJobScroll = readJobScroll(viewport);
        clearScrollIntent();
        renderJobJump(viewport);
    }

    function applyJobScroll(viewport, position) {
        if (position.pinned) {
            viewport.scrollTop = viewport.scrollHeight;
        } else {
            const anchor = position.anchorId && document.getElementById('jobs-conv-message-content')
                .querySelector(`[data-msg-id="${CSS.escape(position.anchorId)}"]:not([data-removing="1"])`);
            viewport.scrollTop = anchor
                ? viewport.scrollTop + anchor.getBoundingClientRect().top
                    - viewport.getBoundingClientRect().top - position.offset
                : position.top;
        }
        visibleJobScroll = { ...readJobScroll(viewport), pinned: position.pinned };
        renderJobJump(viewport);
    }

    function followLiveMessage(viewport) {
        if (!visibleJobScroll.pinned) jobUnreadCount++;
        applyJobScroll(viewport, visibleJobScroll);
    }

    function saveJobScroll(jobId) {
        if (!visibleJobScroll) return;
        const viewport = document.getElementById('jobs-conv-messages');
        if (viewport.clientHeight && !document.querySelector('#jobs-conv-message-content .job-thread-error')) {
            readJobScrollInput(viewport);
            const sameExtent = sameScrollExtent(viewport, visibleJobScroll);
            jobScrollPositions.set(jobId, {
                ...visibleJobScroll,
                pinned: visibleJobScroll.pinned || (sameExtent && isJobNearBottom(viewport)),
            });
        }
        visibleJobScroll = null;
        clearScrollIntent();
        renderJobJump(viewport);
    }

    function setupJobScroll() {
        const viewport = document.getElementById('jobs-conv-messages');
        document.getElementById('job-scroll-anchor').addEventListener('click', () => {
            if (!visibleJobScroll) return;
            clearScrollIntent();
            applyJobScroll(viewport, { pinned: true });
        });
        viewport.addEventListener('scroll', () => readJobScrollInput(viewport));
        viewport.addEventListener('wheel', event => {
            if (event.deltaY && !event.ctrlKey) noteScrollIntent();
        }, { passive: true });
        viewport.addEventListener('touchmove', noteScrollIntent, { passive: true });
        viewport.addEventListener('pointerdown', event => {
            const left = viewport.getBoundingClientRect().left + viewport.clientLeft;
            if (event.button === 0 && (event.clientX < left || event.clientX >= left + viewport.clientWidth)) {
                noteScrollIntent();
            }
        });
        viewport.addEventListener('pointermove', event => {
            if (event.pointerType === 'mouse' && (event.buttons & 1)) noteScrollIntent();
        });
        viewport.addEventListener('keydown', event => {
            if (SCROLL_KEYS.has(event.key) && !event.defaultPrevented
                && !event.target.closest('button, input, textarea, select, [contenteditable]')) {
                noteScrollIntent();
            }
        });
        // Images can resize the content, while the composer and panel resize the viewport.
        const observer = new ResizeObserver(() => {
            if (visibleJobScroll && viewport.clientHeight) {
                readJobScrollInput(viewport);
                applyJobScroll(viewport, visibleJobScroll);
            }
        });
        observer.observe(viewport);
        observer.observe(document.getElementById('jobs-conv-message-content'));
    }

    function restoreJobScroll(viewport, jobId, hasMessages) {
        const position = hasMessages ? jobScrollPositions.get(jobId) : undefined;
        applyJobScroll(viewport, position ?? { top: 0, pinned: viewport.scrollHeight === viewport.clientHeight });
    }

    function retainJobScroll(extantIds) {
        for (const id of jobScrollPositions.keys()) {
            if (!extantIds.has(id)) jobScrollPositions.delete(id);
        }
    }

    return {
        get current() { return visibleJobScroll; },
        captureInput: readJobScrollInput,
        apply: applyJobScroll,
        followLiveMessage,
        restore: restoreJobScroll,
        save: saveJobScroll,
        forget: jobId => jobScrollPositions.delete(jobId),
        retain: retainJobScroll,
        init: setupJobScroll,
    };
}
