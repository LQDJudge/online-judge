$(function () {
    const form = document.getElementById('problem_submit');
    if (!form) return;
    const language = form.querySelector('#id_language');
    const submit = form.querySelector('#submit-button');
    const repeat = form.querySelector('#repeat-submission');
    const run = form.querySelector('#run-button');
    const stop = form.querySelector('#stop-run');
    const box = form.querySelector('#editor-run');
    const input = form.querySelector('#run-input');
    const status = form.querySelector('#run-status');
    const error = form.querySelector('#run-error');
    const output = form.querySelector('#run-output');
    const toggle = form.querySelector('#toggle-run');
    const panel = form.querySelector('#run-panel');
    const labels = box && box.dataset;
    const source = form.querySelector('#id_source');
    const note = form.querySelector('.run-file-note');
    const filename = form.querySelector('#editor-filename');
    const original = filename.textContent;
    const pending = new Set(['QUEUED', 'RUNNING', 'STOPPING']);
    let editor, job, pollTimer, cooldownTimer, readyAt = 0;

    let sending = '', submissions = [], waitSeconds = 0, countdownTimer, duplicate;
    const context = form.elements.submission_context.value;
    let allowed = !!form.getAttribute('action'), canRun = !!run, stale = false;

    // Compare the actual submitted version, including undo and language switches.
    function version() {
        if (!editor.getReadOnly()) return language.value + ':' + source.value;
        return language.value + ':' + JSON.stringify(Array.from(file.files, f => [f.name, f.size, f.lastModified]));
    }

    function blocked() {
        return !allowed || !!sending || waitSeconds > 0;
    }

    function renderSubmit() {
        if (!submit) return;
        const draft = (submissions.length || duplicate) && version();
        if (duplicate && duplicate.version !== draft) duplicate = null;
        repeat.hidden = !duplicate;
        repeat.querySelector('button').disabled = blocked();
        const matching = submissions.find(item => item.version === draft);
        const state = sending || matching?.phase;
        const label = state ? form.dataset[state] : form.dataset.submit;
        submit.disabled = blocked() || !!matching || !!duplicate;
        submit.querySelector('i').hidden = !state;
        const text = submit.querySelector('span');
        if (text.textContent !== label) text.textContent = label;
    }

    function refresh() {
        if (!language) return;
        const option = language.selectedOptions[0];
        const extension = option && option.dataset.extension;
        filename.textContent = extension ? (extension === 'java' ? 'Main.java' : 'main.' + extension) : original;
        renderSubmit();
        if (!run) return;
        const runnable = option && option.dataset.upload === '0';
        const seconds = Math.max(0, Math.ceil((readyAt - Date.now()) / 1000));
        box.hidden = toggle.hidden = !runnable && !job;
        if (note) note.hidden = !runnable;
        run.hidden = !runnable || !!job;
        run.disabled = !canRun || !editor || !runnable || !!job || blocked() || seconds > 0;
        stop.hidden = !job;
        stop.disabled = !job || !job.id || job.stopping;
        const remaining = form.querySelector('#run-cooldown');
        remaining.textContent = seconds && !job ? ' (' + seconds + 's)' : '';
        clearTimeout(cooldownTimer);
        if (seconds) cooldownTimer = setTimeout(refresh, 1000);
    }

    function clearOutput() {
        if (!box) return;
        status.textContent = output.textContent = error.textContent = '';
        error.hidden = true;
    }
    function changed() {
        if (job) job.edited = true;
        else clearOutput();
    }
    const root = form.closest('#problem-workspace');
    const pane = form.closest('#panel-source');
    const file = form.querySelector('#id_source_file');
    const prefix = 'workspace:' + root.dataset.user + ':';
    const problemKey = prefix + root.dataset.problem + ':';
    const font = form.querySelector('#editor-font');
    const wrap = form.querySelector('#editor-wrap');
    const settings = form.querySelector('#editor-settings');
    const message = form.querySelector('#submit-error');
    let current, saving, loading, replacement, revision = 0, dirty = false;

    function stored(key, value) {
        try {
            if (value === undefined) return localStorage.getItem(key);
            localStorage.setItem(key, value);
        } catch (_) { /* Editing is still available when local storage is blocked. */ }
    }

    function saveDraft(force = false) {
        clearTimeout(saving);
        if (current && editor && !editor.getReadOnly() && (dirty || force)) {
            stored(problemKey + current, editor.getValue());
            dirty = false;
        }
    }

    function setLanguage(initial = false) {
        const option = language.selectedOptions[0];
        const id = language.value;
        const runtime = option.dataset.runtime;
        const upload = option.dataset.upload === '1';
        if (!initial) {
            saveDraft();
            file.value = '';
        }
        current = id;
        stored(problemKey + 'language', id);
        file.multiple = runtime === 'OUTPUT';
        file.accept = runtime === 'SCAT' ? '.sb3' : '';
        form.querySelector('#file-upload-hint').textContent = runtime === 'SCAT' ? form.dataset.scratch : form.dataset.output;
        form.querySelector('#editor').hidden = upload;
        form.querySelector('#output-only-upload').style.display = upload ? 'block' : 'none';
        editor.setReadOnly(upload);
        editor.session.setMode('ace/mode/' + option.dataset.ace);
        let value = replacement?.text;
        if (value == null && initial && form.dataset.explicit === '1') value = source.value;
        if (value == null) value = stored(problemKey + id);
        editor.setValue(upload ? '' : value || '', -1);
        // Opening a resubmission must not overwrite another draft on page exit.
        dirty = !!replacement;
        const token = ++revision;
        if (!upload && value == null) {
            $.get(form.dataset.template, {id, problem: root.dataset.problem}).done(template => {
                if (revision === token && !editor.getValue() && template.trim()) editor.setValue(template, -1);
            });
        }
        replacement = null;
        refresh();
        editor.resize(true);
    }

    function initialize() {
        if (editor || loading) return;
        loading = true;
        const widget = form.querySelector('#ace_source');
        if (window.ace) return $(widget).trigger('ace:init');
        const script = document.createElement('script');
        script.src = form.dataset.ace;
        script.onload = () => $(widget).trigger('ace:init');
        script.onerror = () => {
            loading = false;
            if (message) message.textContent = form.dataset.loadError;
        };
        document.head.append(script);
    }
    $(pane).on('editor:show', initialize).on('editor:load', (_, id, text) => {
        replacement = {id, text};
        if (editor) $(language).val(id).trigger('change');
    });
    if (language) {
        function makeDisplayData(data) {
          var site_data = data.attr('data-info');
          var judge_data = data.attr('data-judge-info');
          var display_data = site_data || judge_data;
          return display_data;
        }

        function formatSelection(state) {
          if (!state.id) return state.text; // optgroup
          var data = makeDisplayData($(state.element));
          return $('<span>').text(data ? state.text + ' (' + data + ')' : state.text);
        }

        // Terrible hack, adapted from https://github.com/select2/select2/issues/4436
        $.fn.select2.amd.define('select2/data/customAdapter', ['select2/results', 'select2/utils'], function (Result, Utils) {
          const RefPresenter = function ($element, options, dataAdapter) {
            RefPresenter.__super__.constructor.call(this, $element, options, dataAdapter);
          };
          Utils.Extend(RefPresenter, Result);
          RefPresenter.prototype.bind = function (container, $container) {
            container.on('results:focus', function (params) {
              var data = makeDisplayData($(params.data.element));
              $("#result-version-info").text(data);
            });
            RefPresenter.__super__.bind.call(this, container, $container);
          };
          return RefPresenter;
        });

        const customAdapter = $.fn.select2.amd.require('select2/data/customAdapter');

        $("#id_language").select2({
          templateSelection: formatSelection,
          resultsAdapter: customAdapter
        });

        $('#id_language').on('select2:open', function (evt) {
          var dropdown = $('.select2-dropdown');
          if (!$('#result-version-info').length)
            dropdown.append($("<span id=\"result-version-info\">"));
          dropdown.attr('id', 'language-select2');
        });

        $('#id_judge').on('select2:open', function (evt) {
          var dropdown = $('.select2-dropdown');
          $('#result-version-info').remove();
          dropdown.attr('id', 'judge-select2');
        });
        $(language).on('change', () => {
            changed();
            if (editor) setLanguage();
        });
        settings.onclick = () => {
            const options = form.querySelector('#editor-options');
            options.hidden = !options.hidden;
            settings.setAttribute('aria-expanded', !options.hidden);
        };
        file.onchange = async () => {
            const selected = file.files[0];
            if (!editor) return;
            renderSubmit();
            if (!selected) return;
            if (editor.getReadOnly()) {
                editor.setValue(Array.from(file.files, f => f.name).join('\n'), -1);
                return;
            }
            const token = ++revision;
            try {
                if (selected.size > 4 * 65536) throw new Error();
                const text = await selected.text();
                if (token === revision) editor.setValue(text, -1);
            } catch (_) { message.textContent = form.dataset.uploadError; }
            file.value = '';
        };
    }
    $('#ace_source').on('ace_load', (event, instance) => {
        editor = instance;
        editor.commands.removeCommand('submit');
        editor.commands.removeCommand('Full screen');
        editor.commands.addCommands([
            {name: 'runCustomInput', bindKey: {win: 'Ctrl-Enter', mac: 'Command-Enter|Ctrl-Enter'},
                exec: () => run?.click()},
            {name: 'submitSolution', bindKey: {win: 'Ctrl-Shift-Enter', mac: 'Command-Shift-Enter|Ctrl-Shift-Enter'},
                exec: () => submit?.click()},
            {name: 'save', bindKey: {win: 'Ctrl-S', mac: 'Command-S'}, exec: () => saveDraft(true)}
        ]);
        font.value = stored(prefix + 'font') || 15;
        wrap.checked = stored(prefix + 'wrap') !== 'false';
        font.onchange = () => {
            font.value = Math.min(32, Math.max(10, Number(font.value) || 15));
            editor.setFontSize(Number(font.value));
            stored(prefix + 'font', font.value);
        };
        wrap.onchange = () => {
            editor.session.setUseWrapMode(wrap.checked);
            stored(prefix + 'wrap', wrap.checked);
        };
        font.onchange();
        wrap.onchange();
        editor.setShowPrintMargin(false);
        if (!language) return editor.setReadOnly(true);
        const saved = replacement?.id || (form.dataset.explicit !== '1' && stored(problemKey + 'language'));
        if (saved && Array.from(language.options).some(o => o.value === saved)) $(language).val(saved).trigger('change.select2');
        setLanguage(true);
        editor.session.on('change', () => {
            ++revision;
            dirty = true;
            if (submissions.length || duplicate) renderSubmit();
            changed();
            clearTimeout(saving);
            saving = setTimeout(saveDraft, 300);
        });
    });
    const persistDraft = () => saveDraft();
    window.addEventListener('pagehide', persistDraft);
    window.addEventListener('content:leave', () => {
        persistDraft();
        window.removeEventListener('pagehide', persistDraft);
        ++revision;
        job = null;
        clearTimeout(pollTimer);
        clearTimeout(cooldownTimer);
        clearTimeout(countdownTimer);
        editor?.destroy();
        if (window.ace_source === editor) window.ace_source = null;
    }, {once: true});
    if (!pane.hidden) initialize();

    function countdown(next) {
        clearTimeout(countdownTimer);
        waitSeconds = Math.max(0, Math.ceil((Date.parse(next) - Date.now()) / 1000) || 0);
        form.querySelector('#countdown-timer').textContent = waitSeconds ? form.dataset.wait + ' ' + waitSeconds + 's' : '';
        refresh();
        if (waitSeconds) countdownTimer = setTimeout(() => countdown(next), 1000);
    }
    if (form.dataset.next && allowed) countdown(form.dataset.next);

    function applyPolicy(policy) {
        if (!policy || !submit || !form.getAttribute('action')) return;
        if (policy.context && policy.context !== context) stale = true;
        allowed = !stale && policy.allowed;
        canRun = policy.can_run !== false;
        const attempts = form.querySelector('#attempts-left');
        if (!stale && attempts && policy.left != null) {
            attempts.textContent = policy.left === 1 ? attempts.dataset.one : policy.left + ' ' + attempts.dataset.label;
        }
        form.querySelector('#submission-busy').hidden = !policy.busy;
        if (stale) message.textContent = form.dataset.stale;
        countdown(stale ? null : policy.next);
    }

    $(pane).on('editor:progress', (_, attempts, policy) => {
        submissions = attempts;
        if (!sending) applyPolicy(policy);
        refresh();
    });

    async function prepareOutput(data) {
        const files = data.getAll('source_file');
        let archive = files[0];
        if (!archive?.name) return;
        if (files.length > 1 || !archive.name.endsWith('.zip')) {
            const zip = new JSZip();
            files.forEach(item => zip.file(item.name, item));
            archive = new File([await zip.generateAsync({type: 'blob'})], 'output.zip', {type: 'application/zip'});
        }
        data.set('source_file', archive);
        if (archive.size <= 10 * 1024 * 1024) return;
        const uploader = new DirectUploader({configUrl: form.dataset.uploadUrl});
        const config = await uploader.getConfig(archive, {});
        if (config.storage_type === 'local' || !config.upload_url) return;
        await uploader.uploadFile(archive, config);
        data.delete('source_file');
        data.set('uploaded_file_key', config.file_key);
    }

    $(form).on('submit', event => {
        event.preventDefault();
        if (submit && !submit.disabled) submitDraft();
    });
    if (repeat) repeat.querySelector('button').onclick = () => {
        if (duplicate && duplicate.version === version()) submitDraft(duplicate.id);
    };

    async function submitDraft(repeatOf) {
        if (!editor || blocked()) return;
        if (source.value.length > 65536) {
            message.textContent = form.dataset.tooLong;
            return;
        }
        saveDraft();
        const submittedVersion = version();
        sending = 'sending';
        refresh();
        message.textContent = '';
        const data = new FormData(form);
        if (repeatOf) data.set('repeat_of', repeatOf);
        try {
            if (language.selectedOptions[0].dataset.runtime === 'OUTPUT') {
                sending = 'uploading';
                renderSubmit();
                await prepareOutput(data);
                sending = 'sending';
                renderSubmit();
            }
            const response = await fetch(form.action, {
                method: 'POST', body: data, mode: 'same-origin', redirect: 'error',
                headers: {'X-Requested-With': 'ProblemEditor'}
            });
            const result = await response.json();
            if ('allowed' in result) applyPolicy(result);
            if ((!response.ok && !result.confirm) || !result.id) {
                message.textContent = result.errors?.flat().join(' ') || form.dataset.failed;
                return;
            }
            duplicate = null;
            if (result.confirm) {
                if (version() === submittedVersion) {
                    duplicate = {id: result.id, version: submittedVersion};
                    const link = repeat.querySelector('a');
                    link.href = result.url;
                    link.textContent = '#' + result.id;
                } else {
                    message.textContent = form.dataset.failed;
                }
                return;
            }
            $(pane).trigger('editor:submitted', [result, submittedVersion]);
        } catch (_) {
            message.textContent = sending === 'uploading' ? form.dataset.uploadError : form.dataset.failed;
        } finally {
            sending = '';
            refresh();
        }
    }
    refresh();
    if (!run) return;

    function expand(open) {
        toggle.setAttribute('aria-expanded', open);
        panel.hidden = !open;
        if (editor) editor.resize(true);
    }
    toggle.onclick = () => expand(panel.hidden);
    input.oninput = changed;
    input.onkeydown = event => {
        if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            (event.shiftKey ? submit : run).click();
        }
    };

    async function request(current, action, data = {}) {
        const revision = current.revision;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 12000);
        try {
            const response = await fetch(labels.url, {
                method: 'POST', mode: 'same-origin', signal: controller.signal,
                headers: {'X-CSRFToken': form.querySelector('[name=csrfmiddlewaretoken]').value},
                body: new URLSearchParams({action, id: current.id || '', ...data})
            });
            if (current !== job || current.revision !== revision) return;
            if (response.status === 429) {
                readyAt = Date.now() + (Number(response.headers.get('Retry-After')) || 3) * 1000;
                finish(current, {status: 'RATE_LIMITED'});
                return;
            }
            const result = await response.json();
            if (current !== job || current.revision !== revision) return;
            if (pending.has(result.status)) {
                current.id = result.id || current.id;
                status.textContent = labels[result.status.toLowerCase()];
                refresh();
                if (Date.now() - current.started > 65000) throw new Error('timeout');
                pollTimer = setTimeout(() => request(current, 'status'), action === 'start' ? 300 : 750);
            } else {
                finish(current, result);
            }
        } catch (e) {
            if (current === job && current.revision === revision) finish(current, {status:'UNAVAILABLE'});
        } finally {
            clearTimeout(timeout);
        }
    }

    function finish(current, result) {
        job = null;
        const messages = {
            ALREADY_RUNNING: labels.pending, INVALID_REQUEST: labels.invalid, RATE_LIMITED: '',
            DISABLED: labels.disabled, DISCONNECTED: labels.failed, UNAVAILABLE: labels.failed,
            NOT_FOUND: labels.failed, INTERNAL_ERROR: labels.failed
        };
        const parts = [messages[result.status] ?? labels[result.status.toLowerCase()] ?? result.status];
        if (Number.isFinite(result.time)) parts.push(Math.round(result.time * 1000) + ' ms');
        if (Number.isFinite(result.memory)) parts.push((result.memory / 1024).toFixed(2) + ' MiB');
        if (current.edited) parts.push(labels.previous);
        status.textContent = parts.join(' · ');
        output.textContent = result.stdout || '';
        error.textContent = result.compile_error || result.stderr || '';
        error.hidden = !error.textContent;
        refresh();
    }

    run.onclick = () => {
        if (run.disabled || job || blocked()) return;
        expand(true);
        clearOutput();
        if (!source.value.trim() || Array.from(source.value).length > 65536 || new Blob([input.value]).size > 262144) {
            status.textContent = labels.invalid;
            return;
        }
        job = {started: Date.now(), revision: 0};
        readyAt = job.started + Number(labels.cooldown) * 1000;
        refresh();
        status.textContent = labels.queued;
        request(job, 'start', {source: source.value, stdin: input.value, language: language.selectedOptions[0].dataset.runtime});
    };
    stop.onclick = () => {
        if (!job || !job.id || job.stopping) return;
        clearTimeout(pollTimer);
        job.stopping = true;
        job.revision++;
        refresh();
        status.textContent = labels.stopping;
        request(job, 'cancel');
    };
});
