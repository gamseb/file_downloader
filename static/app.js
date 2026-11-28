'use strict';

// All server data is inserted with textContent / validated attributes only.
// Never build HTML strings from data that came from the server.
(() => {
    const ACTIVE = new Set(['pending', 'queued', 'downloading', 'processing']);
    let lastSnapshot = '';
    let noticeTimer = null;

    const $ = (id) => document.getElementById(id);

    function el(tag, props = {}, ...children) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(props)) {
            if (value === undefined || value === null || value === false) continue;
            if (key === 'class') node.className = value;
            else if (key === 'text') node.textContent = String(value);
            else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2), value);
            else node.setAttribute(key, String(value));
        }
        for (const child of children) {
            if (child === null || child === undefined || child === false) continue;
            node.append(child instanceof Node ? child : document.createTextNode(String(child)));
        }
        return node;
    }

    function showNotice(message) {
        const box = $('notice');
        box.textContent = message;
        box.hidden = false;
        clearTimeout(noticeTimer);
        noticeTimer = setTimeout(() => { box.hidden = true; }, 8000);
    }

    function safeHttpsUrl(value) {
        try {
            const url = new URL(String(value));
            return url.protocol === 'https:' ? url.href : null;
        } catch {
            return null;
        }
    }

    function cssToken(value) {
        return String(value || '').toLowerCase().replace(/[^a-z0-9_-]/g, '');
    }

    function formatFileSize(bytes) {
        const n = Number(bytes);
        if (!Number.isFinite(n) || n <= 0) return '';
        const units = ['Bytes', 'KB', 'MB', 'GB', 'TB'];
        const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
        return `${parseFloat((n / Math.pow(1024, i)).toFixed(2))} ${units[i]}`;
    }

    async function api(path, options = {}) {
        const response = await fetch(path, {
            credentials: 'same-origin',
            ...options,
            headers: { 'Accept': 'application/json', ...(options.headers || {}) },
        });
        let data = {};
        try { data = await response.json(); } catch { /* not JSON */ }
        if (!response.ok || data.error) {
            throw new Error(data.error || `HTTP ${response.status}`);
        }
        return data;
    }

    function postJson(path, body) {
        return api(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
    }

    async function checkApiStatus() {
        try {
            const data = await api('/api/status');
            $('ytDlpWarning').hidden = Boolean(data.yt_dlp_available);
            $('jsRuntimeWarning').hidden = !data.yt_dlp_available || Boolean(data.js_runtime_available);
            $('rdWarning').hidden = Boolean(data.real_debrid_configured);
        } catch (error) {
            console.error('Error checking API status:', error);
        }
    }

    async function submit(form, input, path, field) {
        const value = input.value.trim();
        if (!value) {
            showNotice(field === 'url' ? 'Please enter a URL' : 'Please enter a magnet link');
            return;
        }
        const button = form.querySelector('button');
        button.disabled = true;
        try {
            await postJson(path, { [field]: value });
            input.value = '';
            updateFileList();
        } catch (error) {
            showNotice(`Error: ${error.message}`);
        } finally {
            button.disabled = false;
        }
    }

    async function deleteFile(id) {
        if (!confirm('Are you sure you want to delete this file?')) return;
        try {
            await api(`/delete/${encodeURIComponent(id)}`, { method: 'DELETE' });
            updateFileList();
        } catch (error) {
            showNotice(`Error deleting file: ${error.message}`);
        }
    }

    function downloadLink(href, label, external = false) {
        return el('a', {
            class: 'btn btn-success btn-small',
            href,
            target: external ? '_blank' : null,
            rel: external ? 'noopener noreferrer' : null,
            download: external ? null : '',
            text: label,
        });
    }

    function renderJob(id, job) {
        const status = String(job.status || 'unknown');
        const type = cssToken(job.type) || 'direct';
        const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
        const active = ACTIVE.has(status);
        const message = job.message ? String(job.message) : '';
        const errorText = job.error ? String(job.error) : '';

        let statusLine = `Status: ${status}`;
        if (active && progress) statusLine += ` (${progress}%)`;
        if (type === 'direct' && active && job.downloaded_size) {
            const done = formatFileSize(job.downloaded_size);
            const total = formatFileSize(job.file_size);
            statusLine += ` - ${done}${total ? ` / ${total}` : ''}`;
        }
        if (errorText) statusLine += ` - ${errorText}`;

        const info = el('div', { class: 'file-info' },
            el('div', { class: 'file-name' },
                el('span', { text: job.filename || id }),
                el('span', { class: `badge badge-${type}`, text: type.toUpperCase() })),
            el('div', { class: `file-status status-${cssToken(status)}`, text: statusLine }),
            message ? el('div', { class: 'status-info', text: message }) : null,
            type === 'youtube' && job.video_duration
                ? el('div', { class: 'youtube-info', text: `Duration: ${job.video_duration}` }) : null,
            active ? el('progress', { max: 100, value: progress }) : null,
        );

        const actions = el('div', { class: 'file-actions' });
        if (type === 'direct' && status === 'completed') {
            actions.append(downloadLink(`/download/${encodeURIComponent(id)}`, 'Download'));
        }
        actions.append(el('button', {
            class: 'btn-danger btn-small', type: 'button', text: 'Delete',
            onclick: () => deleteFile(id),
        }));

        const card = el('div', { class: 'file-item' }, el('div', { class: 'file-header' }, info, actions));

        if (type === 'magnet' && status === 'ready' && Array.isArray(job.download_links)) {
            const list = el('div', { class: 'sub-list' }, el('strong', { text: 'Real-Debrid Links:' }));
            for (const link of job.download_links) {
                const href = safeHttpsUrl(link && link.download);
                if (!href) continue;
                list.append(el('div', { class: 'sub-item' },
                    el('span', { class: 'sub-name', text: link.filename || 'file' }),
                    el('span', { class: 'sub-size', text: formatFileSize(link.filesize) }),
                    downloadLink(href, 'Download', true)));
            }
            card.append(list);
        }

        if (type === 'youtube' && status === 'completed' && Array.isArray(job.youtube_files)) {
            const list = el('div', { class: 'sub-list' }, el('strong', { text: 'Files:' }));
            for (const file of job.youtube_files) {
                const index = Number(file && file.index);
                if (!Number.isInteger(index) || index < 0) continue;
                const format = String(file.format || '');
                list.append(el('div', { class: 'sub-item' },
                    el('span', { class: 'sub-name' },
                        el('span', { text: file.filename || `file ${index + 1}` }),
                        el('span', { class: `format-badge format-badge-${cssToken(format)}`, text: format })),
                    el('span', { class: 'sub-size', text: formatFileSize(file.size) }),
                    downloadLink(`/download-youtube/${encodeURIComponent(id)}/${index}`, `Download ${format}`)));
            }
            card.append(list);
        }
        return card;
    }

    async function updateFileList() {
        let data;
        try {
            data = await api('/status');
        } catch (error) {
            console.error('Error updating file list:', error);
            return;
        }
        const snapshot = JSON.stringify(data.downloads || {});
        if (snapshot === lastSnapshot) return;   // avoid re-rendering (keeps focus/hover)
        lastSnapshot = snapshot;

        const downloads = Object.entries(data.downloads || {})
            .sort((a, b) => String(b[1].start_time).localeCompare(String(a[1].start_time)));
        const fileList = $('fileList');
        if (downloads.length === 0) {
            fileList.replaceChildren(el('div', {
                class: 'empty-state',
                text: 'No files yet. Paste a URL or magnet link above to start downloading.',
            }));
            return;
        }
        fileList.replaceChildren(...downloads.map(([id, job]) => renderJob(id, job)));
    }

    document.addEventListener('DOMContentLoaded', () => {
        $('urlForm').addEventListener('submit', (e) => {
            e.preventDefault();
            submit(e.currentTarget, $('urlInput'), '/download', 'url');
        });
        $('magnetForm').addEventListener('submit', (e) => {
            e.preventDefault();
            submit(e.currentTarget, $('magnetInput'), '/magnet', 'magnet');
        });
        checkApiStatus();
        updateFileList();
        setInterval(updateFileList, 2000);
    });
})();
