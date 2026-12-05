import {
    createJobPresentation, jobAssignmentChips, jobWaitingOnChip, jobWatchdogBadge,
    jobPipelineLabels, manualJobStatuses,
} from './presentation.js?v=1';
import { openWaitTarget } from './waiting.js';

// The Jobs panel owns the live records and detail view. The board owns their
// list presentation, filters, selection, drag state and focus restoration.
export function createJobsBoard({
    getJobs, getUnread, attentionReasons = () => [], normalizeRecipient, openJobConversation,
    reorderJobWithinGroup, changeJobStatus, deleteArchiveIds,
}) {
    let _draggedJobId = null;
    let _draggedJobStatus = null;
    let _pendingJobReflowTops = null;
    let _pendingJobReflowTimer = null;
    const _expandedGroups = new Set(['open']); // track which collapsible groups are open across re-renders
    const selectedJobStatuses = new Set(jobPipelineLabels.keys());
    const jobPresentation = createJobPresentation(renderJobsList);
    const idleMinute = 60_000;
    const idleMinimum = 6;
    let listView;
    let jobsPanel;
    let idleTimer;
    let cardTooltip;
    let tooltipAnchor;
    let tooltipTimer;

    function initialize() {
        jobsPanel = document.getElementById('jobs-panel');
        listView = document.getElementById('jobs-list-view');
        if (!jobsPanel || !listView) return;

        const syncView = () => {
            if (!isListVisible()) hideCardTooltip();
            refreshIdleLabels();
        };
        const observer = new MutationObserver(syncView);
        for (const element of [jobsPanel, listView]) {
            observer.observe(element, { attributes: true, attributeFilter: ['class'] });
        }
        document.addEventListener('visibilitychange', syncView);
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' && cardTooltip) {
                hideCardTooltip();
                event.stopPropagation();
            }
        }, true);
        window.addEventListener('resize', positionCardTooltip);
        document.addEventListener('scroll', positionCardTooltip, true);
        syncView();
    }

    function isListVisible() {
        return listView && !document.hidden && !jobsPanel.classList.contains('hidden')
            && !listView.classList.contains('hidden');
    }

    function timestampMs(value) {
        if (typeof value !== 'number' || !Number.isFinite(value)) return null;
        const milliseconds = value * 1000;
        return Math.abs(milliseconds) <= 8.64e15 ? milliseconds : null;
    }

    function idleLabel(job, presentation, escape) {
        if (job.status === 'archived' || job.lifecycle?.core_id === 'core.closed'
                || (presentation.workflow && presentation.filter === 'done')) return '';
        let lastMessage = null;
        for (const message of job.messages || []) {
            if (!message || message.deleted) continue;
            const time = timestampMs(message.timestamp);
            if (time !== null && (lastMessage === null || time > lastMessage)) lastMessage = time;
        }
        const time = lastMessage ?? timestampMs(job.created_at);
        if (time === null) return '';
        const date = new Date(time);
        const source = lastMessage === null ? 'created' : 'last message';
        const detail = escape(`${source} ${date.toLocaleString()}`).replaceAll('"', '&quot;');
        return `<time class="job-idle" datetime="${date.toISOString()}" data-activity-ms="${time}" data-idle-detail="${detail}" hidden>
            <svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" aria-hidden="true"><circle cx="8" cy="8" r="5.5"/><path d="M8 4.5V8l2 1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
            <span></span>
        </time>`;
    }

    function refreshIdleLabels() {
        clearTimeout(idleTimer);
        if (!isListVisible()) return;

        const now = Date.now();
        let nextDelay = idleMinute;
        let hasLabels = false;
        for (const label of listView.querySelectorAll('.job-idle')) {
            if (label.closest('.jobs-group-items.collapsed')) continue;
            hasLabels = true;
            const age = now - Number(label.dataset.activityMs);
            const minutes = Math.floor(age / idleMinute);
            const hidden = minutes < idleMinimum;
            if (label.hidden !== hidden) label.hidden = hidden;
            if (!hidden && label.lastElementChild.textContent !== `${minutes}m`) {
                const detail = `Idle ${minutes} min · ${label.dataset.idleDetail}`;
                label.lastElementChild.textContent = `${minutes}m`;
                label.title = detail;
                label.setAttribute('aria-label', detail);
            }
            const nextMinute = Math.max(idleMinimum, minutes + 1);
            nextDelay = Math.min(nextDelay, nextMinute * idleMinute - age);
        }
        if (hasLabels) idleTimer = setTimeout(refreshIdleLabels, Math.max(1, Math.ceil(nextDelay)));
    }

    function hideCardTooltip() {
        clearTimeout(tooltipTimer);
        cardTooltip?.remove();
        cardTooltip = null;
        tooltipAnchor = null;
    }

    function positionCardTooltip() {
        if (!cardTooltip) return;
        const { left, top, bottom } = tooltipAnchor.getBoundingClientRect();
        const bounds = listView.getBoundingClientRect();
        if (bottom <= bounds.top || top >= bounds.bottom) {
            hideCardTooltip();
            return;
        }
        const margin = 8;
        const waitHint = Boolean(tooltipAnchor.dataset.waitTooltip);
        const minX = waitHint ? bounds.left + margin : margin;
        const maxX = waitHint ? bounds.right - margin : window.innerWidth - margin;
        if (waitHint) cardTooltip.style.maxInlineSize = `${maxX - minX}px`;
        const x = Math.min(left, maxX - cardTooltip.offsetWidth);
        const y = bottom + cardTooltip.offsetHeight + 4 <= window.innerHeight - margin
            ? bottom + 4 : top - cardTooltip.offsetHeight - 4;
        cardTooltip.style.left = `${Math.max(minX, x)}px`;
        cardTooltip.style.top = `${Math.max(margin, y)}px`;
    }

    function attachCardTooltip(anchor) {
        const hideIfInactive = () => {
            if (tooltipAnchor === anchor && !anchor.matches(':hover, :focus-visible')
                    && !cardTooltip.matches(':hover')) hideCardTooltip();
        };
        const show = () => {
            clearTimeout(tooltipTimer);
            const hint = anchor.dataset.waitTooltip;
            if (tooltipAnchor === anchor || (!hint && anchor.scrollWidth <= anchor.clientWidth)) return;
            hideCardTooltip();
            tooltipAnchor = anchor;
            cardTooltip = document.createElement('div');
            cardTooltip.className = 'job-card-tooltip';
            cardTooltip.setAttribute('aria-hidden', 'true');
            cardTooltip.textContent = hint || anchor.textContent;
            cardTooltip.addEventListener('mouseleave', hideIfInactive);
            document.body.appendChild(cardTooltip);
            positionCardTooltip();
        };
        anchor.addEventListener('mouseenter', show);
        anchor.addEventListener('mouseleave', () => {
            if (tooltipAnchor === anchor) tooltipTimer = setTimeout(hideIfInactive, 120);
        });
        anchor.addEventListener('focus', () => {
            if (anchor.matches(':focus-visible')) show();
        });
        anchor.addEventListener('blur', hideIfInactive);
    }

    function _jobSortValue(a) {
        const raw = Number(a?.sort_order);
        return Number.isFinite(raw) ? raw : 0;
    }

    function _compareJobsForList(a, b) {
        const byOrder = _jobSortValue(b) - _jobSortValue(a);
        if (byOrder !== 0) return byOrder;
        return (b.updated_at || 0) - (a.updated_at || 0);
    }

    function _clearJobReorderTargets(container) {
        if (!container) return;
        container.querySelectorAll('.reorder-target-before, .reorder-target-after').forEach((el) => {
            el.classList.remove('reorder-target-before', 'reorder-target-after');
        });
    }

    function _orderedIdsForJobGroup(status) {
        return getJobs()
            .filter(a => a.status === status)
            .sort(_compareJobsForList)
            .map(a => Number(a.id));
    }

    function _flushPendingJobReflow() {
        if (!_pendingJobReflowTops) return;
        const tops = _pendingJobReflowTops;
        _pendingJobReflowTops = null;
        animateJobListReflow(tops);
    }

    function _flipRenderJobs() {
        const prevTops = captureJobCardTops();
        const scrollContainer = document.getElementById('jobs-list-view');
        const scrollY = scrollContainer ? scrollContainer.scrollTop : 0;

        renderJobsList();

        if (scrollContainer) scrollContainer.scrollTop = scrollY;

        // During HTML5 drag lifecycle, some browsers suppress paint/transition work.
        // Queue reflow animation until dragend for reliable visual playback.
        if (_draggedJobId) {
            if (!_pendingJobReflowTops) _pendingJobReflowTops = prevTops;
            if (_pendingJobReflowTimer) clearTimeout(_pendingJobReflowTimer);
            // Fallback in case dragend does not fire (e.g. source node replaced).
            _pendingJobReflowTimer = setTimeout(() => {
                _pendingJobReflowTimer = null;
                _flushPendingJobReflow();
            }, 120);
            return;
        }
        animateJobListReflow(prevTops);
    }

    function renderJobsList() {
        const list = document.getElementById('jobs-list');
        if (!list) return;
        // Preserve in-progress create form across re-renders (save focus state)
        const activeForm = list.querySelector('.job-create-form');
        let savedForm = null, savedFocusSelector = null, savedSelStart = 0, savedSelEnd = 0;
        if (activeForm) {
            const focused = document.activeElement;
            if (focused && activeForm.contains(focused)) {
                savedFocusSelector = focused.tagName.toLowerCase() + (focused.className ? '.' + focused.className.split(' ')[0] : '');
                savedSelStart = focused.selectionStart || 0;
                savedSelEnd = focused.selectionEnd || 0;
            }
            savedForm = activeForm.parentNode.removeChild(activeForm);
        }
        const oldFilters = list.querySelector('.job-group-filters');
        const focusedFilter = oldFilters?.contains(document.activeElement)
            ? document.activeElement.dataset.filter : undefined;
        const focused = document.activeElement;
        const focusedCard = list.contains(focused) ? focused.closest('.job-card') : null;
        const focusedJobId = focusedCard?.dataset.id;
        const focusedJobControl = focused?.matches('.job-mention-chip')
            ? (focused.matches('.job-waiting-on') ? '.job-waiting-on.job-mention-chip' : '.job-assignment-manual.job-mention-chip')
            : focused?.matches('.job-wait-badge') ? '.job-wait-badge'
            : focused?.matches('.job-channel') ? '.job-channel' : '.job-open';
        hideCardTooltip();
        list.innerHTML = '';

        // Jobs are global — show all regardless of channel
        const channelJobs = getJobs();

        const pipelineMode = jobPresentation.hasPlugins();
        const groups = pipelineMode ? Array.from(jobPipelineLabels, ([filter, label]) => {
            const status = manualJobStatuses.get(filter);
            return { key: status ?? filter, label, filter, items: [], readOnly: !status };
        }) : [
            { key: 'open', label: 'TO DO', items: [] },
            { key: 'done', label: 'ACTIVE', items: [] },
            { key: 'archived', label: 'CLOSED', items: [] },
        ];
        const presentations = new Map();
        for (const a of channelJobs) {
            const presentation = jobPresentation.forJob(a);
            presentations.set(a.id, presentation);
            const g = groups.find(g => pipelineMode ? g.filter === presentation.filter : g.key === a.status);
            if (g) g.items.push(a);
        }

        if (pipelineMode) {
            const filters = document.createElement('div');
            const allSelected = selectedJobStatuses.size === jobPipelineLabels.size;
            filters.className = 'job-group-filters';
            filters.setAttribute('role', 'group');
            filters.setAttribute('aria-label', 'Filter Jobs by status');
            for (const [key, label] of [[null, 'All'], ...jobPipelineLabels]) {
                const filter = document.createElement('button');
                filter.type = 'button';
                filter.dataset.filter = key ?? '';
                filter.textContent = label;
                filter.setAttribute('aria-pressed', String(key === null ? allSelected : selectedJobStatuses.has(key)));
                filter.onclick = () => {
                    if (key === null) {
                        if (allSelected) selectedJobStatuses.clear();
                        else for (const status of jobPipelineLabels.keys()) selectedJobStatuses.add(status);
                    } else if (!selectedJobStatuses.delete(key)) {
                        selectedJobStatuses.add(key);
                    }
                    renderJobsList();
                };
                filters.appendChild(filter);
            }
            list.appendChild(filters);
            if (focusedFilter !== undefined) {
                [...filters.children].find(button => button.dataset.filter === focusedFilter)?.focus();
            }
        }

        const visibleGroups = pipelineMode ? groups.filter(group => selectedJobStatuses.has(group.filter)) : groups;
        if (pipelineMode) {
            for (const group of groups.filter(group => !selectedJobStatuses.has(group.filter))) {
                for (const job of group.items.filter(job => attentionReasons(job.id).length)) {
                    list.appendChild(createAttentionReveal(job, group.filter));
                }
            }
        }
        if (pipelineMode && (visibleGroups.length === 0
            || (channelJobs.length > 0 && !visibleGroups.some(group => group.items.length > 0)))) {
            const empty = document.createElement('div');
            empty.className = 'jobs-empty';
            empty.textContent = visibleGroups.length ? 'No Jobs in the selected statuses.' : 'Select a status to see Jobs.';
            list.appendChild(empty);
        } else if (channelJobs.length === 0) {
            const ghost = document.createElement('div');
            ghost.className = 'sb-ghost-card';
            ghost.innerHTML = `
                <div class="sb-ghost-title">Create your first job</div>
                <div class="sb-ghost-meta">Track work items with threaded conversations. Use @mentions to loop in agents.</div>
            `;
            ghost.onclick = () => {
                const btn = document.querySelector('.jobs-create-btn');
                if (btn) btn.click();
            };
            list.appendChild(ghost);
        }

        for (const group of visibleGroups) {
            if (pipelineMode && !channelJobs.length) continue;
            // Sort by explicit manual order first; fallback to recency.
            group.items.sort(_compareJobsForList);

            const isCollapsible = !pipelineMode && (group.key === 'open' || group.key === 'archived');
            const isExpanded = _expandedGroups.has(group.key);
            const isCollapsed = isCollapsible && !isExpanded;
            const header = document.createElement('div');
            header.className = 'jobs-group-header ' + (pipelineMode ? 'job-pipeline-group' : group.key)
                + (isCollapsible ? ' collapsible' : '') + (isCollapsed ? ' collapsed' : '');
            header.dataset.status = group.key;
            const isEmpty = group.items.length === 0;
            header.textContent = isEmpty ? group.label : `${group.label} (${group.items.length})`;
            if (isEmpty) header.classList.add('empty-group');
            if (isCollapsible) {
                header.onclick = () => {
                    header.classList.toggle('collapsed');
                    const container = header.nextElementSibling;
                    if (container) container.classList.toggle('collapsed');
                    if (header.classList.contains('collapsed')) {
                        _expandedGroups.delete(group.key);
                    } else {
                        _expandedGroups.add(group.key);
                    }
                    hideCardTooltip();
                    refreshIdleLabels();
                };
            }

            // Drop target: drag a card from another group onto this header to change its status
            header.addEventListener('dragover', (e) => {
                if (group.readOnly || !_draggedJobId || _draggedJobStatus === group.key) return;
                e.preventDefault();
                header.classList.add('drop-target');
            });
            header.addEventListener('dragleave', () => {
                header.classList.remove('drop-target');
            });
            header.addEventListener('drop', async (e) => {
                e.preventDefault();
                e.stopPropagation();
                header.classList.remove('drop-target');
                const draggedId = _draggedJobId;
                if (group.readOnly || !draggedId || _draggedJobStatus === group.key) return;
                await changeJobStatus(draggedId, group.key);
            });

            list.appendChild(header);

            // Wrap group items in a container for collapsing (CSS grid animation)
            const itemsContainer = document.createElement('div');
            itemsContainer.className = 'jobs-group-items' + (isCollapsed ? ' collapsed' : '');
            const itemsInner = document.createElement('div');
            itemsInner.className = 'jobs-group-items-inner';

            for (const a of group.items) {
                const card = createJobCard(a, group, presentations.get(a.id), pipelineMode, itemsContainer);
                itemsInner.appendChild(card);
            }

            itemsContainer.addEventListener('dragover', (e) => {
                if (_draggedJobStatus !== group.key || !_draggedJobId) return;
                e.preventDefault();
            });
            itemsContainer.addEventListener('drop', async (e) => {
                if (e.target.closest('.job-card') || e.target.closest('.archive-trash-zone')) return;
                const draggedStatus = _draggedJobStatus;
                const draggedId = _draggedJobId;
                _clearJobReorderTargets(itemsContainer);
                if (!draggedStatus || draggedStatus !== group.key || !draggedId) return;
                e.preventDefault();
                const cards = [...itemsContainer.querySelectorAll('.job-card[draggable="true"]')];
                const lastCard = cards[cards.length - 1];
                if (!lastCard) return;
                if (String(lastCard.dataset.id) === String(draggedId)) return;
                await reorderJobWithinGroup(group.key, draggedId, lastCard.dataset.id, true);
            });

            // Add trash zone at the bottom of archived group — always visible
            if (group.key === 'archived' && itemsInner.querySelector('.archive-selectable')) {
                const trashZone = document.createElement('div');
                trashZone.className = 'archive-trash-zone visible';
                trashZone.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg><span class="archive-trash-hint">Drag here to delete</span>`;

                // Click to delete selected items
                trashZone.addEventListener('click', async () => {
                    const selected = [...itemsContainer.querySelectorAll('.archive-selected')];
                    if (selected.length === 0) return;
                    await deleteArchiveIds(selected.map(c => c.dataset.id), trashZone);
                });

                // Drag-and-drop support
                trashZone.addEventListener('dragover', (e) => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; trashZone.classList.add('hover'); _clearJobReorderTargets(itemsInner); });
                trashZone.addEventListener('dragleave', () => { trashZone.classList.remove('hover'); });
                trashZone.addEventListener('drop', async (e) => {
                    e.preventDefault();
                    trashZone.classList.remove('hover');
                    itemsContainer.classList.remove('archive-drag-active');
                    document.body.classList.remove('archive-no-select');
                    let ids;
                    try { ids = JSON.parse(e.dataTransfer.getData('application/x-archive-ids')); } catch { return; }
                    if (!ids || ids.length === 0) return;
                    await deleteArchiveIds(ids, trashZone);
                });

                itemsInner.appendChild(trashZone);
            }

            itemsContainer.appendChild(itemsInner);
            list.appendChild(itemsContainer);
        }
        if (focusedJobId !== undefined) {
            const card = list.querySelector(`.job-card[data-id="${focusedJobId}"]`);
            (card?.querySelector(focusedJobControl) || card?.querySelector('.job-open'))?.focus({ preventScroll: true });
        }

        refreshIdleLabels();

        // Re-insert preserved create form at top and restore focus
        if (savedForm) {
            list.prepend(savedForm);
            if (savedFocusSelector) {
                const el = savedForm.querySelector(savedFocusSelector);
                if (el) {
                    el.focus();
                    try { el.setSelectionRange(savedSelStart, savedSelEnd); } catch {}
                }
            }
        }
    }

    function createAttentionReveal(job, filter) {
        const banner = document.createElement('div');
        banner.className = 'job-attention-strip';
        const label = document.createElement('span');
        label.textContent = `#${job.id} needs your input (hidden by filter)`;
        const show = document.createElement('button');
        show.type = 'button';
        show.textContent = 'Show';
        show.setAttribute('aria-label', `Show Job #${job.id} in the list`);
        show.onclick = () => {
            selectedJobStatuses.add(filter);
            revealAttention([job.id]);
            focusJob(job.id, { preventScroll: true });
        };
        const open = document.createElement('button');
        open.type = 'button';
        open.textContent = 'Open';
        open.setAttribute('aria-label', `Open Job #${job.id}`);
        open.onclick = () => openJobConversation(job.id);
        banner.append(label, show, open);
        return banner;
    }

    function revealAttention(ids) {
        if (!jobPresentation.hasPlugins()) {
            for (const job of getJobs()) if (ids.includes(job.id)) _expandedGroups.add(job.status);
        }
        renderJobsList();
        const list = document.getElementById('jobs-list');
        const card = ids.map(id => list.querySelector(`.job-card[data-id="${id}"]`)).find(Boolean);
        const target = card || list.querySelector('.job-attention-strip');
        if (!target) return;
        const viewport = list.getBoundingClientRect();
        const bounds = target.getBoundingClientRect();
        if (bounds.top < viewport.top) list.scrollTop += bounds.top - viewport.top;
        else if (bounds.bottom > viewport.bottom) list.scrollTop += bounds.bottom - viewport.bottom;
    }

    function createJobCard(a, group, presentation, pipelineMode, itemsContainer) {
        const card = document.createElement('div');
        card.className = 'job-card';
        const { workflow } = presentation;
        const attention = presentation.attention || a.lifecycle?.flags?.includes('attention');
        const assignmentChips = jobAssignmentChips(a, presentation, normalizeRecipient)
            + jobWaitingOnChip(a, normalizeRecipient, getJobs());
        const editableOrder = !group.readOnly && (!pipelineMode || !workflow);
        card.dataset.id = a.id;
        card.onclick = () => openJobConversation(a.id);
        card.addEventListener('selectstart', (e) => e.preventDefault());

        const unread = getUnread(a.id) || 0;
        const reasons = attentionReasons(a.id);
        card.classList.toggle('needs-you', reasons.length > 0);
        if (reasons.length) card.title = `Needs your input: ${reasons.join(', ')}`;

        const unreadHtml = unread > 0
            ? `<span class="job-unread-dot" role="img" title="Unread messages" aria-label="${unread} unread messages">${unread > 99 ? '99+' : unread}</span>`
            : '';
        const escape = window.escapeHtml;
        const title = escape(a.title);
        const id = escape(String(a.id));
        const channel = typeof a.channel === 'string' ? a.channel.trim() : '';
        const channelHtml = channel ? `<span class="job-channel" tabindex="0">#${escape(channel)}</span>` : '';
        const openLabel = `Job #${id}: ${title}${card.title ? `. ${escape(card.title)}` : ''}`.replaceAll('"', '&quot;');
        card.classList.toggle('job-pipeline-card', pipelineMode);
        card.classList.toggle('job-card-attention', Boolean(attention));
        const status = attention ? '<span class="job-attention-dot" title="Workflow attention"></span>'
            : pipelineMode ? '' : `<span class="job-status-dot ${a.status}" title="${group.label}"></span>`;
        const stage = pipelineMode
            ? `<span class="job-stage-badge" data-stage="${group.filter}" title="${escape(group.label)}">${escape(group.label)}</span>`
            : '';
        card.innerHTML = `
            <div class="job-card-header">
                ${status}
                <span class="job-id">#${id}</span>
                ${channelHtml}
                ${stage}
                ${jobWatchdogBadge(a)}
                ${idleLabel(a, presentation, escape)}
                ${unreadHtml}
            </div>
            <button type="button" class="job-title job-open" aria-label="${openLabel}">${title}</button>
            ${assignmentChips ? `<div class="job-card-footer"><span class="job-assignments">${assignmentChips}</span></div>` : ''}
            ${reasons.length ? `<div class="job-attention-reasons">${escape(reasons.join(' · '))}</div>` : ''}
        `;

        for (const anchor of card.querySelectorAll('.job-title, .job-channel, [data-wait-tooltip]')) {
            attachCardTooltip(anchor);
        }
        for (const pill of card.querySelectorAll('.job-mention-chip')) {
            pill.onclick = event => {
                event.stopPropagation();
                openJobConversation(a.id, pill.dataset.mentionTarget);
            };
        }
        const waitLink = card.querySelector('[data-wait-job]');
        if (waitLink) waitLink.onclick = event => openWaitTarget(event, openJobConversation);
        card.draggable = editableOrder;
        card.addEventListener('dragstart', (e) => {
            if (!editableOrder) return;
            hideCardTooltip();
            let ids = [card.dataset.id];
            if (group.key === 'archived') {
                const selected = [...itemsContainer.querySelectorAll('.archive-selected')].map(c => c.dataset.id);
                // If dragging one of the selected cards, drag the whole selection.
                if (selected.length > 0 && selected.includes(card.dataset.id)) {
                    ids = selected;
                }
            }

            _draggedJobId = card.dataset.id;
            _draggedJobStatus = group.key;

            e.dataTransfer.setData('application/x-job-id', String(card.dataset.id));
            e.dataTransfer.setData('application/x-job-status', group.key);
            e.dataTransfer.setData('application/x-job-multi', ids.length > 1 ? '1' : '0');
            e.dataTransfer.setData('application/x-archive-ids', JSON.stringify(ids));
            e.dataTransfer.effectAllowed = 'move';

            card.classList.add('reorder-dragging');
            if (group.key === 'archived') {
                card.classList.remove('archive-holding');
                document.body.classList.add('archive-no-select');
                ids.forEach(id => {
                    const el = itemsContainer.querySelector(`.job-card[data-id="${id}"]`);
                    if (el) el.classList.add('archive-dragging');
                });
                itemsContainer.classList.add('archive-drag-active');

                const trash = itemsContainer.querySelector('.archive-trash-zone');
                if (trash) {
                    trash.classList.add('drop-ready');
                    const hint = trash.querySelector('.archive-trash-hint');
                    if (hint) hint.textContent = ids.length > 1 ? `Drop to delete ${ids.length} jobs` : 'Drop to delete job';
                }
            } else {
                itemsContainer.classList.add('job-reorder-active');
            }
        });
        card.addEventListener('dragover', (e) => {
            if (!editableOrder) return;
            if (_draggedJobStatus !== group.key || !_draggedJobId || _draggedJobId === card.dataset.id) return;
            e.preventDefault();
            // Clear all other indicators first, then set this one
            _clearJobReorderTargets(itemsContainer);
            const rect = card.getBoundingClientRect();
            const before = e.clientY < rect.top + rect.height / 2;
            card.classList.toggle('reorder-target-before', before);
            card.classList.toggle('reorder-target-after', !before);
        });
        card.addEventListener('drop', async (e) => {
            if (!editableOrder) return;
            const draggedId = _draggedJobId;
            const draggedStatus = _draggedJobStatus;
            _clearJobReorderTargets(itemsContainer);
            if (!draggedStatus || draggedStatus !== group.key || !draggedId) return;
            if (draggedId === card.dataset.id) return;
            e.preventDefault();
            e.stopPropagation();
            const rect = card.getBoundingClientRect();
            const insertAfter = e.clientY >= rect.top + rect.height / 2;
            await reorderJobWithinGroup(group.key, draggedId, card.dataset.id, insertAfter);
        });
        card.addEventListener('dragend', () => {
            _draggedJobId = null;
            _draggedJobStatus = null;
            document.body.classList.remove('archive-no-select');
            card.classList.remove('reorder-dragging');
            itemsContainer.classList.remove('job-reorder-active', 'archive-drag-active');
            itemsContainer.querySelectorAll('.archive-dragging').forEach(c => c.classList.remove('archive-dragging'));
            _clearJobReorderTargets(itemsContainer);
            const trash = itemsContainer.querySelector('.archive-trash-zone');
            if (trash) {
                trash.classList.remove('drop-ready', 'hover');
                updateArchiveTrashHint(itemsContainer);
            }
            if (_pendingJobReflowTimer) {
                clearTimeout(_pendingJobReflowTimer);
                _pendingJobReflowTimer = null;
            }
            _flushPendingJobReflow();
        });

        // Archived cards: shift+click for multi-select
        if (editableOrder && group.key === 'archived') {
            card.classList.add('archive-selectable');
            const clearHoldState = () => card.classList.remove('archive-holding');
            card.addEventListener('pointerdown', (e) => {
                if (e.button !== 0) return;
                card.classList.add('archive-holding');
            });
            card.addEventListener('pointerup', clearHoldState);
            card.addEventListener('pointercancel', clearHoldState);
            card.addEventListener('mouseleave', clearHoldState);
            const origOnclick = card.onclick;
            card.onclick = (e) => {
                if (e.shiftKey) {
                    e.stopPropagation();
                    card.classList.toggle('archive-selected');
                    updateArchiveTrashHint(itemsContainer);
                    return;
                }
                origOnclick(e);
            };
        }
        return card;
    }

    function captureJobCardTops() {
        const tops = new Map();
        document.querySelectorAll('#jobs-list .job-card').forEach((card) => {
            const id = Number(card.dataset.id);
            if (!Number.isFinite(id)) return;
            tops.set(id, card.getBoundingClientRect().top);
        });
        return tops;
    }

    function animateJobListReflow(prevTops) {
        if (!prevTops || prevTops.size === 0) return;
        const moved = [];
        document.querySelectorAll('#jobs-list .job-card').forEach((card) => {
            const id = Number(card.dataset.id);
            if (!prevTops.has(id)) return;
            const previous = prevTops.get(id);
            const next = card.getBoundingClientRect().top;
            const dy = previous - next;
            if (Math.abs(dy) < 1) return;
            moved.push({ card, dy });
        });
        if (moved.length === 0) return;

        // FLIP: set initial offset (no transition)
        for (const { card, dy } of moved) {
            card.style.transition = 'none';
            card.style.transform = `translateY(${dy}px)`;
        }

        // Force the browser to commit the offset before starting the transition
        void document.body.offsetHeight;

        // Use setTimeout to escape any browser D&D paint suppression logic
        setTimeout(() => {
            for (const { card } of moved) {
                card.style.transition = 'transform 260ms cubic-bezier(0.22, 1, 0.36, 1)';
                card.style.transform = 'translateY(0)';
                const cleanup = () => {
                    card.style.transition = '';
                    card.style.transform = '';
                    card.removeEventListener('transitionend', cleanup);
                };
                card.addEventListener('transitionend', cleanup);
                // Fallback cleanup in case transitionend doesn't fire
                setTimeout(cleanup, 300);
            }
        }, 20);
    }

    function updateArchiveTrashHint(container) {
        const trash = container.querySelector('.archive-trash-zone');
        if (!trash) return;
        const count = container.querySelectorAll('.archive-selected').length;
        const hint = trash.querySelector('.archive-trash-hint');
        if (count > 0) {
            trash.classList.add('has-selection');
            hint.textContent = `Delete ${count} selected`;
        } else {
            trash.classList.remove('has-selection');
            hint.textContent = 'Drag here to delete';
        }
    }

    function focusJob(jobId, options) {
        const list = document.getElementById('jobs-list');
        const card = list.querySelector(`.job-card[data-id="${jobId}"]`);
        if (card && !card.closest('.jobs-group-items.collapsed')) {
            card.querySelector('.job-open').focus(options);
        } else {
            list.focus(options);
        }
    }

    return {
        initialize,
        render: renderJobsList,
        focusJob,
        revealAttention,
        registerPresentation: jobPresentation.register,
        orderedIds: _orderedIdsForJobGroup,
        flipRender: _flipRenderJobs,
        captureCardTops: captureJobCardTops,
        animateReflow: animateJobListReflow,
    };
}
