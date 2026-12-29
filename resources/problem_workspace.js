$(function () {
    const root = document.getElementById('problem-workspace');
    if (!root) return;
    const get = id => root.querySelector('#' + id);
    const mobile = matchMedia('(max-width: 799px)');
    const openEditor = document.getElementById('open-editor');
    const left = get('content-left');
    const sidebar = get('content-right');
    const details = get('panel-details');
    const editor = get('panel-source');
    const tabs = Array.from(get('editor-tabs').querySelectorAll('[role=tab]'));
    const divider = get('editor-divider');
    const key = 'workspace:' + root.dataset.user + ':';
    const filter = get('history-filter');
    const list = get('history-list');
    const latest = get('latest-submission');
    const sources = new WeakMap();
    const attempts = new Map();
    let failures = 0, historyLoaded = false, unreadVerdict;
    const historyIcon = get('history-tab').querySelector('i');
    const idleIcon = historyIcon.className;
    let active = get('panel-statement').hidden ? 'editorial' : 'statement';
    let previous = active, historyRequest, timer, lastId, receiver, polls;

    function preference(name, value) {
        try {
            if (value === undefined) return localStorage.getItem(key + name);
            localStorage.setItem(key + name, value);
        } catch (_) { /* Storage is optional. */ }
    }
    let open = !!editor && (root.dataset.open === '1' ||
        (!mobile.matches && preference('open') === 'true' && !location.hash));

    // Only fetch the missing reading panel. Keep both drafts and the editor mounted.
    async function loadPanel(name, panel) {
        if (!panel.hasAttribute('data-unloaded') || panel.hasAttribute('aria-busy')) return;
        panel.setAttribute('aria-busy', 'true');
        panel.textContent = list.dataset.loading;
        const url = new URL(get(name + '-tab').href);
        url.searchParams.set('panel', '1');
        try {
            const response = await fetch(url, {mode: 'same-origin', redirect: 'error'});
            if (!response.ok || response.headers.get('X-Problem-Panel') !== name) throw new Error();
            panel.innerHTML = await response.text();
            renderKatex(panel);
            window.initCommentAreas?.(panel);
            panel.removeAttribute('data-unloaded');
        } catch (_) {
            const retry = document.createElement('button');
            retry.className = 'action-btn small';
            retry.textContent = panel.dataset.retry;
            retry.onclick = () => loadPanel(name, panel);
            panel.replaceChildren(panel.dataset.failed + ' ', retry);
        } finally {
            panel.removeAttribute('aria-busy');
        }
    }

    const positions = new Map();
    const stateFor = problemTab => ({problem: root.dataset.problem, problemTab});
    if (get('editorial-tab')) {
        history.replaceState(stateFor(active), '', location.href);
        $(root).on('workspace:restore', (_, name) => select(name, true));
    }

    function select(name, restoring = false) {
        const changed = active !== name;
        if (changed) positions.set(active, window.scrollY);
        const reading = name === 'statement' || name === 'editorial';
        // Tools such as Details and the mobile editor are temporary views.
        // Only switching between the two shareable pages creates history entries.
        if (changed && reading && get('editorial-tab')) {
            const page = get(name + '-tab');
            const onEditorial = location.pathname === get('editorial-tab').pathname;
            if (!restoring && onEditorial !== (name === 'editorial')) {
                history.pushState(stateFor(name), '', page.href);
            }
            document.title = page.dataset.title;
        }
        active = name;
        if (name === 'history') unreadVerdict = null;
        updateHistoryIcon();
        if (reading || name === 'history') previous = name;
        for (const tab of tabs) {
            const selected = tab.id === name + '-tab';
            tab.parentElement.classList.toggle('active', selected);
            tab.setAttribute('aria-selected', selected);
            tab.tabIndex = selected ? 0 : -1;
            if (!tab.parentElement.hidden) get(tab.getAttribute('aria-controls')).hidden = !selected;
        }
        if (reading) loadPanel(name, get('panel-' + name));
        if (changed) {
            const tab = get(name + '-tab');
            const bar = tab.closest('ul');
            if (bar.scrollWidth > bar.clientWidth) bar.scrollLeft = tab.offsetLeft - (bar.clientWidth - tab.offsetWidth) / 2;
            window.scrollTo(0, positions.get(name) || 0);
        }
        if (name !== 'history' && !attempts.size) stopHistory();
        if (name === 'history') loadHistory();
        if (editor && !editor.hidden) $(editor).trigger('editor:show');
    }

    function layout(name = active) {
        const split = open && !mobile.matches;
        const tabbed = split || mobile.matches;
        root.classList.toggle('split', split);
        root.closest('main').classList.toggle('editing', split);
        sidebar.hidden = tabbed;
        get('details-tab').parentElement.hidden = !tabbed;
        get('source-tab').parentElement.hidden = !mobile.matches;
        details.classList.toggle('info-float', tabbed);
        if (tabbed) {
            left.append(details);
            details.setAttribute('role', 'tabpanel');
            details.setAttribute('aria-labelledby', 'details-tab');
        } else {
            sidebar.querySelector('.info-float').append(details);
            details.hidden = false;
            details.removeAttribute('role');
            details.removeAttribute('aria-labelledby');
        }
        if (editor) {
            if (mobile.matches) editor.setAttribute('role', 'tabpanel');
            else editor.removeAttribute('role');
            divider.hidden = !split;
            editor.hidden = !split;
        }
        select(get(name + '-tab').parentElement.hidden ? previous : name);
    }

    function toggleEditor(show) {
        // Anchor the paragraph currently being read as the statement reflows.
        const anchor = Array.from(get('panel-' + active).querySelectorAll('.content-description > *'))
            .find(el => el.getBoundingClientRect().bottom > 70);
        const top = anchor?.getBoundingClientRect().top;
        open = show;
        if (!mobile.matches) preference('open', show);
        if (!show) fullscreen(false);
        layout(show && mobile.matches ? 'source' : previous);
        if (anchor && !mobile.matches) window.scrollBy(0, anchor.getBoundingClientRect().top - top);
        (show ? get('hide-editor') : mobile.matches ? get(active + '-tab') : openEditor).focus({preventScroll: true});
    }

    function fullscreen(enabled) {
        editor.classList.toggle('fullscreen', enabled);
        get('expand-editor').setAttribute('aria-pressed', enabled);
        get('expand-editor').firstElementChild.className = enabled ? 'fa fa-compress' : 'fa fa-expand';
    }

    for (const tab of tabs) {
        tab.onclick = event => {
            if ((!editor && tab.id === 'source-tab') || event.ctrlKey || event.metaKey || event.shiftKey) return;
            event.preventDefault();
            if (tab.id === active + '-tab') return;
            if (tab.id === 'source-tab') toggleEditor(true);
            else select(tab.id.split('-')[0]);
        };
        tab.onkeydown = event => {
            const visible = tabs.filter(t => !t.parentElement.hidden);
            const index = visible.indexOf(tab), n = visible.length;
            const next = {ArrowLeft: (index+n-1)%n, ArrowRight: (index+1)%n, Home: 0, End: n-1, ' ': index}[event.key];
            if (next === undefined) return;
            event.preventDefault();
            visible[next].focus();
            // Moving focus past Editorial should never reveal a solution.
            if (event.key === ' ') visible[next].click();
        };
    }

    if (editor) {
        const bar = divider.querySelector('[role=separator]');
        let width = Number(preference('width')) || 40;
        function resize(percent) {
            width = Math.min(65, Math.max(25, percent));
            root.style.setProperty('--statement-width', width + '%');
            bar.setAttribute('aria-valuenow', Math.round(width));
        }
        resize(width);
        bar.onpointerdown = e => {
            if (e.button === 0) bar.setPointerCapture(e.pointerId);
        };
        bar.onpointermove = e => {
            if (!bar.hasPointerCapture(e.pointerId)) return;
            const rect = root.getBoundingClientRect();
            resize(100 * (e.clientX - rect.left) / rect.width);
        };
        bar.onlostpointercapture = () => preference('width', width);
        bar.ondblclick = () => { resize(40); preference('width', width); };
        bar.onkeydown = e => {
            if (!['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
            e.preventDefault();
            resize(width + (e.key === 'ArrowLeft' ? -2 : 2));
            preference('width', width);
        };
        openEditor.onclick = event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey) return;
            event.preventDefault();
            toggleEditor(true);
        };
        divider.querySelector('button').onclick = get('hide-editor').onclick = () => toggleEditor(false);
        get('expand-editor').onclick = () => fullscreen(!editor.classList.contains('fullscreen'));
        root.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !event.defaultPrevented && editor.classList.contains('fullscreen')) fullscreen(false);
        });
        $(editor).on('editor:submitted', (_, result, version) => {
            fullscreen(false);
            lastId = String(result.id);
            attempts.set(lastId, {version, phase: 'queued'});
            publishProgress();
            latest.href = result.url;
            latest.hidden = true;
            latest.textContent = '#' + result.id;
            $(filter).val(filter.options[0].value).trigger('change.select2');
            select('history');
            if (left.getBoundingClientRect().top < 50) window.scrollTo(0, 0);
        });
        new ResizeObserver(() => {
            if (editor.isConnected && !editor.hidden) window.ace_source?.resize?.(true);
        }).observe(get('editor'));
    }

    // Socket messages are invalidations only. Always render server-filtered verdicts.
    window.addEventListener('content:leave', () => {
        mobile.onchange = null;
        stopHistory();
    }, {once: true});
    function stopHistory() {
        clearTimeout(timer);
        historyRequest?.abort();
        receiver?.destroy();
        receiver = null;
    }

    function updateHistoryIcon() {
        const pending = attempts.size && active !== 'history';
        historyIcon.className = pending ? 'fa fa-spinner fa-spin' : idleIcon;
        if (unreadVerdict?.verdictClass) historyIcon.classList.add(unreadVerdict.verdictClass);
        historyIcon.classList.toggle('has-update', !!unreadVerdict || !!pending);
        get('history-tab').title = unreadVerdict?.label || '';
    }

    function publishProgress(policy) {
        updateHistoryIcon();
        $(editor).trigger('editor:progress', [Array.from(attempts.values()), policy]);
    }

    function watchHistory() {
        // A filtered list may omit our pending submissions. Keep watching the
        // versions sent from this editor independently of the selected view.
        const pending = attempts.size ? Array.from(attempts.values()) :
            Array.from(list.querySelectorAll('[data-pending]'), row => row.dataset);
        if (!pending.length || (!attempts.size && active !== 'history') || !root.isConnected) return stopHistory();
        const channels = pending.map(item => item.channel).filter(Boolean);
        if (channels.length && !receiver && window.io && window.EventReceiver) {
            const start = Number(pending.find(item => item.channel).start);
            receiver = new EventReceiver(list.dataset.events, channels, start, message => {
                if (['grading-end', 'internal-error', 'compile-error', 'grading-begin', 'processing', 'aborted'].includes(message.type)) {
                    clearTimeout(timer);
                    timer = setTimeout(() => loadHistory(true), 180);
                }
            });
        }
        const live = receiver?.isConnected() && channels.length === pending.length;
        clearTimeout(timer);
        timer = setTimeout(() => loadHistory(true), live ? 15000 : Math.min(5000, 1500 + polls * 250));
    }

    function updateRows(doc, mineOnly) {
        for (const row of list.querySelectorAll('[data-pending]')) {
            const next = doc.querySelector('[data-id="' + row.dataset.id + '"]');
            if (!next) {
                if (!mineOnly) row.remove();
                continue;
            }
            // Keep the link, keyboard focus and any expanded preview intact.
            const summary = row.querySelector('.history-toggle');
            summary.querySelector('strong').replaceWith(next.querySelector('strong').cloneNode(true));
            if (next.hasAttribute('data-pending')) {
                row.dataset.pending = next.dataset.pending;
            } else {
                row.removeAttribute('data-pending');
                const score = next.querySelector('.attempt-score');
                if (score) summary.append(score);
                if (row.open) previewSource(row);
            }
        }
    }

    async function loadHistory(update = false) {
        if (!root.isConnected || (active !== 'history' && !attempts.size)) return stopHistory();
        if (!update) {
            stopHistory();
            historyLoaded = false;
            polls = failures = 0;
            list.textContent = list.dataset.loading;
        } else {
            ++polls;
        }
        historyRequest?.abort();
        const controller = historyRequest = new AbortController();
        // A failed initial fetch leaves no rows to patch. Retry the full list
        // without resetting the retry budget or changing the selected filter.
        const patchRows = update && historyLoaded;
        const mineOnly = patchRows && attempts.size > 0;
        const url = new URL(mineOnly ? filter.options[0].value : filter.value, location.href);
        if (!update) get('full-history').href = url.href;
        url.searchParams.set('editor', '1');
        if (patchRows) url.searchParams.set('refresh', '1');
        if (mineOnly) url.searchParams.set('watch', Array.from(attempts.keys()).join(','));
        if (attempts.size || (editor && filter.selectedIndex === 0)) url.searchParams.set('policy', '1');
        try {
            if (polls > 60) throw new Error();
            const response = await fetch(url, {signal: controller.signal, mode: 'same-origin', redirect: 'error'});
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (controller.signal.aborted || !root.isConnected) return;
            const doc = new DOMParser().parseFromString(html, 'text/html');
            failures = 0;
            const policy = JSON.parse(response.headers.get('X-Editor-Policy'));
            if (patchRows) updateRows(doc, mineOnly);
            else list.replaceChildren(...doc.body.children);
            historyLoaded = true;
            const rows = patchRows ? doc : list;
            if ((attempts.size || policy) && (mineOnly || filter.selectedIndex === 0)) {
                for (const [id, item] of attempts) {
                    const row = rows.querySelector('[data-id="' + id + '"]');
                    if (!row) continue;
                    if (!row.dataset.pending) {
                        attempts.delete(id);
                        // Use the server-rendered label and color so hidden results stay hidden.
                        if (active !== 'history' && id === lastId) {
                            const verdict = row.querySelector('.history-toggle strong');
                            const label = '#' + id + ' · ' + verdict.textContent.trim();
                            unreadVerdict = {verdictClass: verdict.className, label};
                            get('grading-announcement').textContent = label;
                        }
                    } else {
                        item.phase = row.dataset.pending;
                        if (row.dataset.channel) {
                            item.channel = row.dataset.channel;
                            item.start = row.dataset.start;
                        }
                    }
                }
                publishProgress(policy);
            }
            latest.hidden = !lastId || filter.selectedIndex !== 0 || !!list.querySelector('[data-id="' + lastId + '"]');
            watchHistory();
        } catch (e) {
            if (controller.signal.aborted) return;
            if (!update) list.textContent = list.dataset.failed;
            if (polls < 60 && ++failures < 4 && (attempts.size || update)) return watchHistory();
            stopHistory();
            latest.hidden = !lastId || filter.selectedIndex !== 0;
            list.textContent = list.dataset.failed;
            // A disconnected watcher must not leave a draft locked indefinitely.
            if (attempts.size) {
                attempts.clear();
                publishProgress();
                get('submit-error').textContent = get('problem_submit').dataset.failed;
            }
        }
    }

    $(filter).select2({minimumResultsForSearch: Infinity, width: 'resolve'}).on('change', () => loadHistory());
    get('refresh-history').onclick = () => loadHistory();
    list.onclick = event => {
        const button = event.target.closest('button[data-language]');
        if (!button || !confirm(list.dataset.confirm)) return;
        const text = sources.get(button.closest('details'));
        toggleEditor(true);
        $(editor).trigger('editor:load', [button.dataset.language, text]);
        editor.scrollIntoView({block: 'nearest'});
    };
    list.addEventListener('toggle', event => {
        if (event.target.open) previewSource(event.target);
    }, true);

    async function previewSource(row) {
        const code = row.querySelector('.attempt-source');
        if (!code || sources.has(row) || row.hasAttribute('data-pending')) return;
        code.textContent = list.dataset.loading;
        try {
            const response = await fetch(code.dataset.url, {mode: 'same-origin', redirect: 'error'});
            if (!response.ok) throw new Error();
            const preview = await response.json();
            sources.set(row, preview.source);
            code.innerHTML = preview.highlighted_source;
            const load = row.querySelector('[data-language]');
            if (load && editor && get('id_language')?.querySelector('option[value="' + load.dataset.language + '"]')) load.hidden = false;
        } catch (_) { code.textContent = list.dataset.failed; }
    };
    mobile.onchange = () => {
        if (!root.isConnected) { mobile.onchange = null; return; }
        layout(mobile.matches && open ? 'source' : active);
    };
    layout(mobile.matches && open ? 'source' : active);
});

$(function () {
    const dialog = document.getElementById('problem-question');
    if (!dialog?.showModal || !window.fetch) return;
    const form = dialog.querySelector('#ticket-form');
    const submit = form.querySelector('button[type=submit]');
    const errors = form.querySelectorAll('[data-error-for]');
    function showErrors(messages = {}) {
        for (const error of errors) {
            const field = error.dataset.errorFor;
            error.textContent = messages[field]?.join(' ') || '';
            error.hidden = !error.textContent;
            form.elements[field]?.setAttribute('aria-invalid', String(!error.hidden));
        }
    }
    const sent = document.getElementById('question-sent');
    const trigger = document.querySelector('.problem-help .ticket-link');
    if (!trigger || !sent) return;

    trigger.setAttribute('aria-haspopup', 'dialog');
    trigger.addEventListener('click', event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        dialog.showModal();
        form.elements.title.focus();
    });
    for (const close of dialog.querySelectorAll('[data-close]')) {
        close.onclick = () => dialog.close();
    }

    form.onsubmit = async event => {
        event.preventDefault();
        if (submit.disabled) return;
        const label = submit.textContent;
        const data = new FormData(form);
        submit.disabled = true;
        submit.textContent = form.dataset.sending;
        form.inert = true;
        showErrors();
        try {
            const response = await fetch(form.action, {
                method: 'POST', body: data, mode: 'same-origin', redirect: 'error',
                headers: {'X-Requested-With': 'TicketDialog'}
            });
            const result = await response.json();
            if (response.status === 400 && result.errors) return showErrors(result.errors);
            if (response.status !== 201 || !result.url) throw new Error();
            if (!dialog.isConnected) return;
            form.reset();
            dialog.close();
            sent.querySelector('a').href = result.url;
            sent.hidden = false;
            const count = Number(form.dataset.count) + 1;
            form.dataset.count = count;
            for (const badge of document.querySelectorAll('#problem-workspace [data-ticket-count]')) {
                badge.textContent = badge.closest('.problem-help') ? '(' + count + ')' : count;
                badge.hidden = false;
                badge.parentElement.hidden = false;
                const row = badge.closest('.link-row');
                if (row) row.hidden = false;
            }
        } catch (_) {
            showErrors({__all__: [form.dataset.error]});
        } finally {
            form.inert = false;
            submit.disabled = false;
            submit.textContent = label;
            if (dialog.open) form.querySelector('[aria-invalid=true]')?.focus();
        }
    };
});
