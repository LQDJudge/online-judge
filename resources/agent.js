(() => {
  let dispose = () => {};
  let navigation;
  let beforeNavigate = async () => {};
  const positions = new Map();

  function renderMath(container) {
    if (window.katex && typeof window.renderKatex === 'function') {
      window.renderKatex(container);
    }
  }

  async function navigate(url, html, push = true) {
    try { await beforeNavigate(); } catch (_) { return; }
    if (navigation) navigation.abort();
    const controller = new AbortController();
    navigation = controller;
    try {
      if (!html) {
        const response = await fetch(url, {credentials: 'same-origin', signal: controller.signal});
        if (!response.ok || response.redirected) { window.location.assign(response.url || url); return; }
        html = await response.text();
      }
      if (controller.signal.aborted) return;
      const next = new DOMParser().parseFromString(html, 'text/html').getElementById('agent-chat-page');
      const current = document.getElementById('agent-chat-page');
      if (!next || !current) { window.location.assign(url); return; }
      dispose();
      current.replaceWith(next);
      if (push) history.pushState({agentChat: true}, '', url);
      dispose = initialize(next);
    } catch (error) {
      if (error.name !== 'AbortError') window.location.assign(url);
    }
  }
  window.addEventListener('popstate', () => navigate(window.location.href, null, false));
  window.addEventListener('pagehide', () => dispose());
  window.addEventListener('pageshow', event => {
    if (event.persisted) dispose = initialize(document.getElementById('agent-chat-page'));
  });

  function initialize(page) {
    if (!page) return () => {};
    renderMath(page);
    const listeners = new AbortController();
    const on = (element, event, callback, options = {}) => element.addEventListener(event, callback, {...options, signal: listeners.signal});
    function fitViewport() {
      const viewport = window.visualViewport;
      const bottom = viewport ? viewport.offsetTop + viewport.height : window.innerHeight;
      const height = Math.max(0, bottom - page.getBoundingClientRect().top);
      page.style.setProperty('--agent-chat-height', `${height}px`);
      page.classList.toggle('agent-short-viewport', height < 550);
      const controls = page.querySelector('.agent-composer-status');
      const conversation = page.querySelector('.agent-conversation');
      if (controls && conversation) page.style.setProperty('--agent-settings-height', `${Math.max(80, controls.getBoundingClientRect().top - conversation.getBoundingClientRect().top - 8)}px`);
    }
    fitViewport();
    on(window, 'resize', fitViewport, {passive: true});
    if (window.visualViewport) {
      on(window.visualViewport, 'resize', fitViewport, {passive: true});
      on(window.visualViewport, 'scroll', fitViewport, {passive: true});
    }
    const transcript = page.querySelector('#agent-transcript');
    const form = page.querySelector('#agent-chat-form');
    const input = page.querySelector('#agent-message');
    const send = page.querySelector('#agent-send');
    const stop = page.querySelector('#agent-stop');
    const working = page.querySelector('#agent-working');
    const error = page.querySelector('#agent-chat-error');
    const connection = page.querySelector('#agent-connection');
    const jump = page.querySelector('#agent-jump');
    const ledgers = new Map();
    let active = null;
    let sending = false;
    let disposed = false;
    const settingsSavers = [];
    const flushSettings = () => Promise.all(settingsSavers.map(save => save()));
    beforeNavigate = flushSettings;
    let timer;
    let socket;
    let websocketReady = false;
    let renewing = false;
    let renewal;
    let polling = false;
    let pollAgain = false;
    const draftKey = `lqdoj-agent-${page.dataset.owner}-${form ? form.dataset.thread : 'new'}-draft`;
    page.querySelectorAll('.agent-chat-settings').forEach(panel => {
      on(panel, 'toggle', fitViewport);
      on(page, 'pointerdown', event => { if (!panel.contains(event.target)) panel.open = false; });
      on(page, 'keydown', event => {
        if (event.key === 'Escape' && panel.open) { panel.open = false; panel.querySelector('summary').focus(); }
      });
    });
    const hasAttachments = target => Boolean(target.querySelector('[name=attachment]')?.files.length || target.querySelector('[name=my_file]')?.value);
    page.querySelectorAll('.agent-attachments').forEach(panel => {
      on(page, 'pointerdown', event => { if (!panel.contains(event.target)) panel.open = false; });
      on(page, 'keydown', event => {
        if (event.key === 'Escape' && panel.open) { panel.open = false; panel.querySelector('summary').focus(); }
      });
      const upload = panel.querySelector('[name=attachment]');
      const select = panel.querySelector('[name=my_file]');
      const selected = panel.querySelector('.agent-selected-files');
      const update = () => {
        const files = [...Array.from(upload.files).map(file => file.name), select.value].filter(Boolean);
        selected.textContent = files.join(', ');
        panel.querySelector('summary').dataset.fileCount = files.length || '';
      };
      on(upload, 'change', update); on(select, 'change', update);
      let loaded = false;
      on(panel, 'toggle', async () => {
        if (!panel.open || loaded) return;
        loaded = true;
        try {
          const data = await jsonResponse(await fetch(page.dataset.filesUrl, {credentials: 'same-origin'}));
          if (disposed) return;
          data.files.forEach(file => { const option = document.createElement('option'); option.value = file.name; option.textContent = file.name; select.append(option); });
        } catch (_) { loaded = false; if (!disposed) showError(page.dataset.filesError); }
      });
    });
    const search = page.querySelector('#agent-thread-search');
    on(search, 'input', () => {
      const query = search.value.toLocaleLowerCase().trim();
      let count = 0;
      page.querySelectorAll('.agent-thread').forEach(thread => {
        thread.hidden = !thread.dataset.title.toLocaleLowerCase().includes(query);
        if (!thread.hidden) count++;
      });
      page.querySelector('#agent-no-matches').hidden = count !== 0 || !query;
    });
    on(page, 'click', event => {
      const link = event.target.closest('.agent-thread, .agent-new-thread, [data-agent-chat-link]');
      if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      navigate(link.href);
    });
    page.querySelectorAll('[data-prompt]').forEach(button => {
      on(button, 'click', () => {
        const message = page.querySelector('#id_message');
        message.value = button.dataset.prompt;
        message.dispatchEvent(new Event('input'));
        message.focus();
      });
    });

    function remember(element) {
      try { sessionStorage.setItem(draftKey, element.value); } catch (_) { /* Storage may be disabled. */ }
    }
    function restore(element) {
      try { if (!element.value) element.value = sessionStorage.getItem(draftKey) || ''; } catch (_) { /* Storage may be disabled. */ }
    }
    function resize(element) {
      element.style.height = 'auto';
      element.style.height = `${Math.min(element.scrollHeight, 180)}px`;
      fitViewport();
    }
    function showError(message) {
      if (!error) return;
      error.textContent = message;
      error.hidden = !message;
    }
    async function jsonResponse(response) {
      let data;
      try { data = await response.json(); }
      catch (_) { throw new Error(page.dataset.requestError); }
      if (!response.ok) {
        const fields = Object.values(data.fields || {}).flat().map(field => field.message).join(' ');
        throw new Error(fields || data.error || page.dataset.requestError);
      }
      return data;
    }

    for (const [modelName, reasoningName] of [['model', 'reasoning'], ['review_model', 'review_reasoning']]) {
      const model = page.querySelector(`[name="${modelName}"]`);
      const reasoning = page.querySelector(`[name="${reasoningName}"]`);
      if (!model || !reasoning) continue;
      const update = () => {
        const supported = /^(gpt-|Claude-)/i.test(model.value);
        reasoning.disabled = !supported;
        if (!supported) reasoning.value = '';
      };
      on(model, 'change', update);
      update();
    }
    page.querySelectorAll('.agent-settings form:not(.agent-delete-thread)').forEach(settingsForm => {
      let version = 0, savedVersion = 0, pending, debounce, saveError;
      const status = settingsForm.querySelector('.agent-settings-save-status');
      const setStatus = (text, state = 'gray') => {
        if (disposed || !status) return;
        status.textContent = text;
        status.classList.remove('gray', 'green', 'red'); status.classList.add(state);
      };
      const save = () => {
        clearTimeout(debounce);
        if (pending) return pending;
        if (savedVersion === version) return Promise.resolve();
        pending = Promise.resolve().then(async () => {
          try {
            while (savedVersion < version) {
              const requestedVersion = version;
              setStatus(page.dataset.settingsSaving);
              if (!settingsForm.checkValidity()) throw new Error(page.dataset.settingsError);
              const data = await jsonResponse(await fetch(settingsForm.action, {method:'POST', body:new FormData(settingsForm), credentials:'same-origin', headers:{'Accept':'application/json'}, keepalive:true}));
              savedVersion = requestedVersion;
              if (!disposed && data.title) {
                page.dataset.title = data.title;
                const selected = page.querySelector('.agent-thread.selected');
                if (selected) { selected.dataset.title = data.title; selected.querySelector('.agent-thread-title').textContent = data.title; }
              }
            }
            setStatus(page.dataset.settingsSaved, 'green');
            if (!disposed && error?.textContent === saveError) showError('');
            saveError = null;
          } catch (failure) {
            const message = failure.message || page.dataset.settingsError;
            saveError = message;
            setStatus(message, 'red');
            if (!disposed) { settingsForm.closest('details').open = true; showError(message); }
            throw failure;
          } finally { pending = null; }
        });
        return pending;
      };
      settingsSavers.push(save);
      const changed = () => {
        version++;
        setStatus(page.dataset.settingsSaving);
        clearTimeout(debounce);
        debounce = setTimeout(() => save().catch(() => {}), 400);
      };
      on(settingsForm, 'input', changed);
      on(settingsForm, 'change', changed);
      on(settingsForm, 'submit', event => { event.preventDefault(); version++; save().catch(() => {}); });
    });

    const deleteForm = page.querySelector('.agent-delete-thread');
    if (deleteForm) on(deleteForm, 'submit', async event => {
      event.preventDefault();
      if (!window.confirm(deleteForm.dataset.confirm)) return;
      const button = deleteForm.querySelector('button');
      button.disabled = true;
      try {
        const data = await jsonResponse(await fetch(deleteForm.action, {
          method: 'POST', body: new FormData(deleteForm), credentials: 'same-origin',
          headers: {'Accept': 'application/json'},
        }));
        beforeNavigate = async () => {};
        if (input) input.value = '';
        await navigate(data.url);
        try { sessionStorage.removeItem(draftKey); } catch (_) { /* Storage may be disabled. */ }
        if (form) positions.delete(form.dataset.thread);
      } catch (failure) {
        button.disabled = false;
        showError(failure.message || page.dataset.requestError);
      }
    });

    const newForm = page.querySelector('#agent-new-chat-form');
    if (newForm) {
      const firstMessage = page.querySelector('#id_message');
      const button = newForm.querySelector('button[type=submit]');
      restore(firstMessage);
      resize(firstMessage);
      on(firstMessage, 'input', () => { remember(firstMessage); resize(firstMessage); });
      on(firstMessage, 'keydown', event => {
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && !button.disabled) {
          event.preventDefault();
          newForm.requestSubmit();
        }
      });
      on(newForm, 'submit', async event => {
        event.preventDefault();
        if (disposed || sending) return;
        showError('');
        sending = true;
        button.disabled = true;
        try {
          const data = await jsonResponse(await fetch(newForm.action, {method: 'POST', body: new FormData(newForm), credentials: 'same-origin', headers: {'Accept': 'application/json'}}));
          if (disposed) return;
          try { sessionStorage.removeItem(draftKey); } catch (_) { /* Storage may be disabled. */ }
          await navigate(data.url, data.html);
        } catch (failure) {
          if (!disposed) { showError(failure.message); button.disabled = false; }
        } finally { sending = false; }
      });
    }
    if (!form) return () => { disposed = true; listeners.abort(); };

    restore(input);
    resize(input);
    on(input, 'input', () => { remember(input); resize(input); });
    on(input, 'keydown', event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        if (!send.disabled) form.requestSubmit();
      }
    });
    function nearBottom() { return transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 100; }
    function scrollDown() { transcript.scrollTop = transcript.scrollHeight; jump.hidden = true; }
    on(transcript, 'scroll', () => { jump.hidden = nearBottom(); positions.set(form.dataset.thread, transcript.scrollTop); }, {passive: true});
    on(jump, 'click', scrollDown);
    function followUpdate(callback) {
      const follow = nearBottom();
      const position = transcript.scrollTop;
      callback();
      if (follow) scrollDown();
      else { transcript.scrollTop = position; jump.hidden = false; }
    }
    function setActive(turn) {
      active = turn;
      send.disabled = Boolean(turn) || sending || input.disabled;
      stop.hidden = !turn;
      working.hidden = !turn;
      working.textContent = page.dataset.working;
      if (turn) stop.dataset.url = turn.dataset.cancelUrl || stop.dataset.url;
    }
    function ledger(turn) {
      if (!ledgers.has(turn.dataset.runId)) ledgers.set(turn.dataset.runId, new window.AgentStreamLedger());
      return ledgers.get(turn.dataset.runId);
    }
    function message(role, content) {
      const article = document.createElement('article');
      article.className = `agent-message agent-message-${role}`;
      const label = document.createElement('div');
      label.className = 'agent-message-label';
      label.textContent = role === 'user' ? page.dataset.you : page.dataset.agent;
      const body = document.createElement('div');
      body.className = role === 'user' ? 'agent-message-text' : 'agent-message-body content-description';
      body.textContent = content;
      article.append(label, body);
      return article;
    }
    function findMessage(turn, key) {
      return Array.from(turn.querySelectorAll('[data-message-key]')).find(element => element.dataset.messageKey === key);
    }
    function renderBody(article, value) {
      const body = article.querySelector('.agent-message-body');
      // Both partial and complete HTML come from Django's sanitized renderer.
      if (value.content_html) body.innerHTML = value.content_html;
      else body.textContent = value.content;
      renderMath(body);
    }
    function appendEvent(turn, event) {
      if (!ledger(turn).record(event)) return;
      const events = turn.querySelector('.agent-run-events');
      if (event.kind === 'assistant') {
        let article = event.message_key && findMessage(turn, event.message_key);
        if (!article) { article = message('assistant', ''); events.append(article); }
        article.dataset.messageKey = event.message_key || '';
        article.dataset.eventId = event.id;
        article.classList.remove('agent-message-streaming');
        article.querySelector('.agent-message-label').textContent = page.dataset.agent;
        renderBody(article, event);
      } else {
        const activity = event.activity || {key: `event-${event.id}`, label: page.dataset.activity, state: 'completed', state_label: '', icon: 'cog', context: ''};
        let details = Array.from(events.querySelectorAll('.agent-action')).find(node => node.dataset.actionKey === activity.key);
        if (!details) {
          details = document.createElement('details');
          details.className = 'agent-tool-event agent-action';
          details.dataset.actionKey = activity.key;
          details.dataset.tool = activity.name || '';
          const summary = document.createElement('summary');
          const icon = document.createElement('i');
          icon.className = `fa fa-${/^[a-z-]+$/.test(activity.icon) ? activity.icon : 'cog'} agent-action-icon`;
          icon.setAttribute('aria-hidden', 'true');
          const text = document.createElement('span'); text.className = 'agent-action-text';
          const label = document.createElement('strong'); label.className = 'agent-action-label';
          const context = document.createElement('span'); context.className = 'agent-action-context';
          const result = document.createElement('span'); result.className = 'agent-action-summary';
          const links = document.createElement('span'); links.className = 'agent-action-links';
          text.append(label, context, result, links);
          const state = document.createElement('span'); state.className = 'agent-action-state';
          const chevron = document.createElement('i'); chevron.className = 'fa fa-angle-down agent-action-chevron'; chevron.setAttribute('aria-hidden', 'true');
          summary.append(icon, text, state, chevron);
          const body = document.createElement('div'); body.className = 'agent-action-details';
          details.append(summary, body);
          let group = events.lastElementChild;
          if (!group?.classList.contains('agent-action-group')) {
            group = document.createElement('div');
            group.className = 'agent-action-group';
            group.setAttribute('role', 'group'); group.setAttribute('aria-label', page.dataset.activity);
            events.append(group);
          }
          group.append(details);
        }
        // Socket delivery can arrive after HTTP recovery or out of order.
        if (!details.dataset.state || (activity.phase || 0) >= Number(details.dataset.phase || 0)) {
          details.dataset.state = activity.state;
          details.dataset.phase = activity.phase || 0;
          if (activity.name) details.dataset.tool = activity.name;
          details.querySelector('.agent-action-label').textContent = activity.label;
          details.querySelector('.agent-action-state').textContent = activity.state_label;
        }
        if (details.dataset.state === 'running' && !['queued', 'running'].includes(turn.dataset.status)) {
          details.dataset.state = 'interrupted';
          details.querySelector('.agent-action-state').textContent = page.dataset.interruptedAction;
        }
        if (activity.context) details.querySelector('.agent-action-context').textContent = activity.context;
        if (activity.summary) details.querySelector('.agent-action-summary').textContent = activity.summary;
        if (activity.links?.length) {
          const links = details.querySelector('.agent-action-links');
          links.replaceChildren();
          activity.links.forEach(value => {
            if (typeof value.url !== 'string' || /[\\\x00-\x1f]/.test(value.url)) return;
            const local = value.url.startsWith('/') && !value.url.startsWith('//');
            const image = activity.name === 'upload_image' && /^https:\/\//.test(value.url);
            if (!local && !image) return;
            const link = document.createElement('a'); link.href = value.url; link.textContent = value.label;
            if (image) { link.target = '_blank'; link.rel = 'noopener'; }
            links.append(link);
          });
        }
        const content = document.createElement('pre');
        content.dataset.eventId = event.id;
        try { content.textContent = JSON.stringify(JSON.parse(event.content), null, 2); }
        catch (_) { content.textContent = event.content; }
        details.querySelector('.agent-action-details').append(content);
      }
    }
    function applyStream(turn, stream) {
      if (!ledger(turn).accept(stream)) return;
      let article = findMessage(turn, stream.message_key);
      if (!article) { article = message('assistant', ''); turn.querySelector('.agent-run-events').append(article); }
      article.dataset.messageKey = stream.message_key;
      article.dataset.revision = stream.revision;
      article.classList.toggle('agent-message-streaming', ['queued', 'running'].includes(turn.dataset.status));
      article.querySelector('.agent-message-label').textContent = `${page.dataset.agent} · ${['queued', 'running'].includes(turn.dataset.status) ? page.dataset.streaming : page.dataset.interrupted}`;
      renderBody(article, stream);
    }
    function addTurn(data) {
      let turn = Array.from(transcript.querySelectorAll('.agent-turn')).find(element => element.dataset.runId === (data.run_id || data.id));
      if (turn) return turn;
      turn = document.createElement('div');
      turn.className = 'agent-turn';
      turn.dataset.runId = data.run_id || data.id;
      turn.dataset.url = data.events_url;
      turn.dataset.cancelUrl = data.cancel_url;
      turn.dataset.cursor = 0;
      turn.dataset.status = data.status;
      const userMessage = message('user', data.prompt || '');
      (data.attachments || []).forEach(file => {
        if (file.expired) { const label = document.createElement('span'); label.className = 'agent-attachment-link'; label.textContent = file.name + ' · ' + page.dataset.expiredFileLabel; userMessage.append(label); return; }
        const link = document.createElement('a'); link.className = 'agent-attachment-link';
        link.href = file.url; link.target = '_blank'; link.rel = 'noopener';
        if (file.kind === 'image') { const image = document.createElement('img'); image.src = file.url; image.alt = file.name; link.append(image); }
        const label = document.createElement('span'); label.textContent = file.name; link.append(label); userMessage.append(link);
      });
      turn.append(userMessage);
      const events = document.createElement('div');
      events.className = 'agent-run-events';
      const footer = document.createElement('div');
      footer.className = 'agent-run-footer';
      const status = document.createElement('span');
      status.className = 'agent-run-status';
      status.textContent = data.status_label;
      const usage = document.createElement('span');
      usage.className = 'agent-run-usage';
      const runError = document.createElement('p');
      runError.className = 'agent-run-error red';
      runError.hidden = true;
      footer.append(status, usage);
      turn.append(events, footer, runError);
      transcript.querySelector('.agent-chat-empty')?.remove();
      transcript.append(turn);
      return turn;
    }
    function applyStatus(turn, data) {
      if (data.goal_title) updateTitle(data.goal_title);
      const stage = status => status === 'queued' ? 0 : (status === 'running' ? 1 : 2);
      if (stage(data.status) < stage(turn.dataset.status)) return;
      turn.dataset.status = data.status;
      if (!['queued', 'running'].includes(data.status)) {
        if (active === turn) { working.hidden = true; stop.hidden = true; }
        turn.querySelectorAll('.agent-message-streaming').forEach(article => {
          article.classList.remove('agent-message-streaming');
          article.querySelector('.agent-message-label').textContent = `${page.dataset.agent} · ${page.dataset.interrupted}`;
        });
        turn.querySelectorAll('.agent-action[data-state=running]').forEach(action => {
          action.dataset.state = 'interrupted';
          action.querySelector('.agent-action-state').textContent = page.dataset.interruptedAction;
        });
      }
      turn.querySelector('.agent-run-status').textContent = data.status_label;
      turn.querySelector('.agent-run-usage').textContent = `${page.dataset.tokens}: ${data.input_tokens} / ${data.output_tokens}${data.usage_complete ? '' : ` (${page.dataset.incomplete})`}`;
      const runError = turn.querySelector('.agent-run-error');
      runError.textContent = data.error;
      runError.hidden = !data.error;
      if (data.stream) applyStream(turn, data.stream);
      if (data.cancel_requested && active === turn) working.textContent = page.dataset.stopping;
    }
    function updateTitle(title) {
      if (typeof title !== 'string' || !title || title.length > 150) return;
      const previousTitle = page.dataset.title;
      page.dataset.title = title;
      const field = page.querySelector('.agent-chat-settings [name=title]');
      if (field && field.value === previousTitle) field.value = title;
      const thread = page.querySelector('.agent-thread.selected');
      if (thread) { thread.dataset.title = title; thread.querySelector('.agent-thread-title').textContent = title; }
    }
    async function refreshDrafts() {
      try {
        const response = await fetch(window.location.href, {credentials: 'same-origin'});
        if (!response.ok || disposed) return;
        const copy = new DOMParser().parseFromString(await response.text(), 'text/html');
        const panel = copy.getElementById('agent-draft-panel');
        const old = page.querySelector('#agent-draft-panel');
        if (panel && old) { panel.open = old.open; old.replaceWith(panel); }
      } catch (_) { /* Existing draft links remain available. */ }
    }
    function finishTurn(turn) {
      turn.querySelectorAll('.agent-message-streaming').forEach(article => {
        article.querySelector('.agent-message-label').textContent = `${page.dataset.agent} · ${page.dataset.interrupted}`;
      });
      if (active === turn) setActive(null);
      stop.disabled = false;
      page.querySelector('.agent-thread.selected .agent-live-dot')?.remove();
      refreshDrafts();
    }
    async function poll(turn) {
      clearTimeout(timer);
      if (disposed || active !== turn) return;
      if (polling) { pollAgain = true; return; }
      polling = true;
      let next = websocketReady ? 20000 : 1500;
      let keep = true;
      try {
        const response = await fetch(`${turn.dataset.url}?after=${turn.dataset.cursor || 0}`, {credentials: 'same-origin'});
        if (disposed) return;
        if ([401, 403, 404].includes(response.status)) {
          showError(page.dataset.requestError); setActive(null); send.disabled = true; socket?.disconnect(); keep = false; return;
        }
        const data = await jsonResponse(response);
        followUpdate(() => {
          data.events.forEach(event => {
            appendEvent(turn, event);
            // Only ordered HTTP recovery advances the durable cursor. Socket
            // delivery may be reordered or lost; its events are deduplicated.
            turn.dataset.cursor = Math.max(Number(turn.dataset.cursor), event.id);
          });
          applyStatus(turn, data);
        });
        working.textContent = data.cancel_requested ? page.dataset.stopping : page.dataset.working;
        if (data.events.length === 100) next = 50;
        else if (!['queued', 'running'].includes(turn.dataset.status)) { finishTurn(turn); keep = false; }
      } catch (_) {
        if (!disposed) working.textContent = page.dataset.reconnecting;
        next = 4000;
      } finally {
        polling = false;
        if (keep && !disposed && active === turn) {
          timer = setTimeout(() => poll(turn), pollAgain ? 50 : next);
          pollAgain = false;
        }
      }
    }
    function connectionState(ready) {
      websocketReady = ready;
      connection.textContent = ready ? page.dataset.live : (socket ? page.dataset.reconnecting : page.dataset.fallback);
      connection.classList.toggle('connected', ready);
      if (active) { clearTimeout(timer); timer = setTimeout(() => poll(active), ready ? 50 : 1000); }
    }
    async function authorize() {
      if (renewing || disposed || !page.dataset.grantUrl || !window.io) return;
      renewing = true;
      try {
        const response = await fetch(page.dataset.grantUrl, {credentials: 'same-origin', cache: 'no-store'});
        if ([401, 403, 404].includes(response.status)) {
          socket?.disconnect(); connectionState(false); clearInterval(renewal); showError(page.dataset.requestError); return;
        }
        const grant = await jsonResponse(response);
        if (disposed || !grant.enabled) { connectionState(false); return; }
        if (!socket) {
          socket = window.io(grant.url, {autoConnect: false, auth: {role: 'client', grant: grant.grant}, transports: ['websocket'], reconnectionDelay: 500, reconnectionDelayMax: 4000, timeout: 5000});
          socket.on('connect', () => {
            socket.emit('start-msg', {start: 0});
            socket.timeout(5000).emit('set-filter', {filter: [grant.channel]}, (failure, result) => {
              if (!disposed) connectionState(!failure && result?.status === 'success');
            });
          });
          socket.on('message', async envelope => {
            if (disposed || envelope.channel !== grant.channel) return;
            const data = envelope.message;
            if (data.type === 'agent_thread_title') { updateTitle(data.title); return; }
            let turn = Array.from(transcript.querySelectorAll('.agent-turn')).find(element => element.dataset.runId === data.run_id);
            if (!turn && data.type === 'agent_status' && ['queued', 'running'].includes(data.status)) {
              try {
                const fresh = await jsonResponse(await fetch(data.events_url, {credentials: 'same-origin', cache: 'no-store'}));
                if (disposed || !['queued', 'running'].includes(fresh.status)) return;
                turn = Array.from(transcript.querySelectorAll('.agent-turn')).find(element => element.dataset.runId === data.run_id);
                if (!turn) followUpdate(() => { turn = addTurn(fresh); setActive(turn); });
                poll(turn);
              } catch (_) { return; }
            }
            if (!turn) return;
            followUpdate(() => {
              if (data.type === 'agent_stream') applyStream(turn, data.stream);
              else if (data.type === 'agent_event') appendEvent(turn, data.event);
              else if (data.type === 'agent_status') applyStatus(turn, data);
            });
            if (data.type === 'agent_status' && active === turn && !['queued', 'running'].includes(data.status)) poll(turn);
          });
          socket.on('disconnect', () => { if (!disposed) { connectionState(false); setTimeout(authorize, 500); } });
          socket.on('connect_error', () => { if (!disposed) connectionState(false); });
          socket.on('error', () => { if (!disposed) { socket.disconnect(); connectionState(false); } });
          socket.connect();
        } else {
          socket.auth = {role: 'client', grant: grant.grant};
          if (!socket.connected) socket.connect();
          else socket.timeout(5000).emit('renew-grant', {grant: grant.grant}, (failure, result) => {
            if (failure || result?.status !== 'success') { socket.disconnect(); connectionState(false); }
          });
        }
      } catch (_) { if (!disposed) connectionState(false); }
      finally { renewing = false; }
    }

    transcript.querySelectorAll('.agent-turn').forEach(turn => {
      turn.querySelectorAll('[data-event-id]').forEach(element => {
        ledger(turn).record({id: element.dataset.eventId, kind: element.classList.contains('agent-message-assistant') ? 'assistant' : 'tool', message_key: element.dataset.messageKey});
      });
      turn.querySelectorAll('[data-message-key][data-revision]').forEach(element => ledger(turn).accept({message_key: element.dataset.messageKey, revision: element.dataset.revision}));
    });
    on(form, 'submit', async event => {
      event.preventDefault();
      const text = input.value.trim();
      if ((!text && !hasAttachments(form)) || active || sending || input.disabled) return;
      showError(''); sending = true; send.disabled = true;
      try {
        await flushSettings();
        const body = new FormData(form); body.set('message', text);
        const data = await jsonResponse(await fetch(form.action, {method: 'POST', body, credentials: 'same-origin', headers: {'Accept': 'application/json'}}));
        if (disposed) return;
        data.prompt = data.prompt || text;
        const turn = addTurn(data);
        if (input.value.trim() === text) input.value = '';
        const upload = form.querySelector('[name=attachment]');
        const selected = form.querySelector('[name=my_file]');
        const label = form.querySelector('.agent-selected-files');
        if (upload) upload.value = '';
        if (selected) selected.value = '';
        if (label) label.textContent = '';
        const attachmentButton = form.querySelector('.agent-attachments > summary');
        if (attachmentButton) attachmentButton.dataset.fileCount = '';
        remember(input); resize(input); setActive(turn); scrollDown(); poll(turn);
      } catch (failure) { if (!disposed) showError(failure.message); }
      finally {
        sending = false;
        if (!disposed) { send.disabled = Boolean(active) || input.disabled; input.focus({preventScroll: true}); }
      }
    });
    on(stop, 'click', async () => {
      if (!active || stop.disabled) return;
      stop.disabled = true;
      working.textContent = page.dataset.stopping;
      try {
        const body = new FormData(); body.set('csrfmiddlewaretoken', form.querySelector('[name=csrfmiddlewaretoken]').value);
        const response = await fetch(stop.dataset.url, {method: 'POST', body, credentials: 'same-origin', headers: {'Accept': 'application/json'}});
        if (!response.ok) throw new Error('Cancellation failed');
        if (!disposed && active) poll(active);
      } catch (_) { if (!disposed) { stop.disabled = false; showError(page.dataset.requestError); } }
    });
    const runningTurn = Array.from(transcript.querySelectorAll('.agent-turn')).find(turn => ['queued', 'running'].includes(turn.dataset.status));
    if (runningTurn) { setActive(runningTurn); poll(runningTurn); }
    if (positions.has(form.dataset.thread)) transcript.scrollTop = positions.get(form.dataset.thread);
    else scrollDown();
    connectionState(false);
    authorize();
    renewal = setInterval(authorize, 30000);
    return () => { flushSettings().catch(() => {}); disposed = true; listeners.abort(); remember(input); positions.set(form.dataset.thread, transcript.scrollTop); clearTimeout(timer); clearInterval(renewal); socket?.disconnect(); };
  }
  dispose = initialize(document.getElementById('agent-chat-page'));
})();
