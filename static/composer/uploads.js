export function createUploads({ state, uploadFiles, uploadAttachment, createAttachmentPreview, repositionScrollAnchor, updateSendButton }) {
    let pendingAttachments = [];
    let channelUploads = 0;

    // --- File and image paste/drop ---

    function setupPaste() {
        document.addEventListener('paste', async (e) => {
            const items = e.clipboardData?.items;
            if (!items) return;

            // Route to job upload if job input is focused
            const jobInput = document.body.classList.contains('main-job') && document.getElementById('input');
            const isJobFocused = jobInput && document.activeElement === jobInput;

            const files = Array.from(items).filter(item => item.kind === 'file')
                .map(item => item.getAsFile()).filter(Boolean);
            if (files.length) {
                e.preventDefault();
                if (!isJobFocused && document.body.classList.contains('main-job')) return;
                await uploadFiles(files, isJobFocused);
            }
        });
    }

    function setupDragDrop() {
        const dropzone = document.getElementById('dropzone');
        let dragCount = 0;

        document.addEventListener('dragenter', (e) => {
            e.preventDefault();
            dragCount++;
            if (e.dataTransfer?.types?.includes('Files')) {
                dropzone.classList.remove('hidden');
            }
        });

        document.addEventListener('dragleave', (e) => {
            e.preventDefault();
            dragCount--;
            if (dragCount <= 0) {
                dragCount = 0;
                dropzone.classList.add('hidden');
            }
        });

        document.addEventListener('dragover', (e) => {
            e.preventDefault();
        });

        document.addEventListener('drop', async (e) => {
            e.preventDefault();
            dragCount = 0;
            dropzone.classList.add('hidden');

            const files = e.dataTransfer?.files;
            if (!files) return;

            const target = document.elementFromPoint(e.clientX, e.clientY) || e.target;
            if (!(target instanceof Element)) return;
            const conversation = target.closest('#jobs-conversation-view, .main-job #chat-composer');
            const inJob = Boolean(conversation && !conversation.closest('.hidden, [hidden], [inert]'));
            // The Jobs list and resize grip are outside the Job composer and the channel.
            if (!inJob && (target.closest('#jobs-panel') || document.body.classList.contains('main-job'))) return;
            await uploadFiles(Array.from(files), inJob);
        });
    }

    async function uploadImage(file, channel = state.activeChannel) {
        const status = document.getElementById('attachment-status');
        if (channel !== state.activeChannel) return `${file.name}: channel changed. Please attach the file again.`;
        channelUploads++;
        updateSendButton();
        status.textContent = `Uploading ${file.name}…`;
        try {
            const data = await uploadAttachment(file);
            if (channel !== state.activeChannel) throw new Error('Channel changed. Please attach the file again.');
            pendingAttachments.push(data);
            renderAttachments();
            status.textContent = '';
        } catch (error) {
            status.textContent = `${file.name}: ${error.message}`;
            return status.textContent;
        } finally {
            channelUploads--;
            updateSendButton();
        }
    }

    function renderAttachments() {
        const container = document.getElementById('attachments');
        container.innerHTML = '';

        pendingAttachments.forEach((att, i) => {
            container.appendChild(createAttachmentPreview(att, () => removeAttachment(i)));
        });
        repositionScrollAnchor();
        updateSendButton();
    }

    function removeAttachment(index) {
        pendingAttachments.splice(index, 1);
        renderAttachments();
    }

    function clearAttachments() {
        pendingAttachments = [];
        document.getElementById('attachments').innerHTML = '';
        repositionScrollAnchor();
    }

    return { get pendingAttachments() { return pendingAttachments; },
        get channelUploads() { return channelUploads; }, setupPaste, setupDragDrop, uploadImage, clearAttachments };
}
