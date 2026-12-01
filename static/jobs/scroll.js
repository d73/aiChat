const JOB_BOTTOM_THRESHOLD = 32;

// Keep an anchor per thread and track the viewport currently being read.
export function createJobScroll() {
    const jobScrollPositions = new Map();
    let visibleJobScroll = null;

    function readJobScroll(viewport) {
        const top = viewport.getBoundingClientRect().top;
        const bottom = top + viewport.clientHeight;
        const anchor = Array.from(document.getElementById('jobs-conv-message-content').children).find(message => {
            if (!message.dataset.msgId || message.dataset.removing === '1') return false;
            const rect = message.getBoundingClientRect();
            return rect.bottom > top && rect.top < bottom;
        });
        return {
            top: viewport.scrollTop,
            maxTop: viewport.scrollHeight - viewport.clientHeight,
            pinned: isJobNearBottom(viewport),
            anchorId: anchor?.dataset.msgId,
            offset: anchor ? anchor.getBoundingClientRect().top - top : 0,
        };
    }

    function isJobNearBottom(viewport) {
        return viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= JOB_BOTTOM_THRESHOLD;
    }

    function readJobScrollInput(viewport) {
        if (!visibleJobScroll || !viewport.clientHeight) return;
        const maxTop = viewport.scrollHeight - viewport.clientHeight;
        // Layout can clamp scrollTop before the resize observer runs.
        if (viewport.scrollTop !== Math.min(visibleJobScroll.top, maxTop)) {
            visibleJobScroll = readJobScroll(viewport);
        }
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
    }

    function saveJobScroll(jobId) {
        if (!visibleJobScroll) return;
        const viewport = document.getElementById('jobs-conv-messages');
        if (viewport.clientHeight && !document.querySelector('#jobs-conv-message-content .job-thread-error')) {
            readJobScrollInput(viewport);
            const sameExtent = viewport.scrollHeight - viewport.clientHeight === visibleJobScroll.maxTop;
            jobScrollPositions.set(jobId, {
                ...visibleJobScroll,
                pinned: visibleJobScroll.pinned || (sameExtent && isJobNearBottom(viewport)),
            });
        }
        visibleJobScroll = null;
    }

    function setupJobScroll() {
        const viewport = document.getElementById('jobs-conv-messages');
        viewport.addEventListener('scroll', () => readJobScrollInput(viewport));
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
        restore: restoreJobScroll,
        save: saveJobScroll,
        forget: jobId => jobScrollPositions.delete(jobId),
        retain: retainJobScroll,
        init: setupJobScroll,
    };
}
