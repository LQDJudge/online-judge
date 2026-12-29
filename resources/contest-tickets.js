(() => {
    const button = document.getElementById('my-tickets');
    if (!button) return;
    const badge = button.querySelector('.ticket-count');
    const dialog = document.getElementById('ticket-inbox');
    const content = dialog.querySelector('[data-inbox-content]');
    const error = dialog.querySelector('[role=alert]');
    const notice = document.getElementById('ticket-alert');
    const seen = new Set();
    let unread = [];
    let latest, timeout, loading;

    function dismiss() {
        clearTimeout(timeout);
        notice.hidden = true;
    }

    function showCount() {
        const count = new Set(unread.map(reply => reply.ticket)).size;
        badge.textContent = count ? (count > 99 ? '99+' : count) : '';
        if (!unread.some(reply => reply.ticket === Number(notice.dataset.ticket))) dismiss();
    }

    // A read receipt covers only messages actually rendered in this thread.
    // A reply that arrived during the request stays unread.
    async function markViewed() {
        if (document.hidden) return;
        const viewed = unread.filter(({message}) =>
            (dialog.open && content.querySelector('[data-message="' + message + '"]')) ||
            document.querySelector('#messages > #message-' + message));
        if (!viewed.length) return;
        const ids = viewed.map(reply => reply.id);
        ids.forEach(id => seen.add(id));
        unread = unread.filter(reply => !seen.has(reply.id));
        showCount();
        try {
            const result = await $.post(button.dataset.read, {'notification_ids[]': ids}, null, 'json');
            const bell = $('#notification');
            bell.parent().toggleClass('notification-open', result.new_unread_count > 0);
            bell.children('sub').remove();
            if (result.new_unread_count) $('<sub class="unread_boxes">').text(result.new_unread_count).appendTo(bell);
        } catch (_) {
            // Retry from the next authoritative poll.
            ids.forEach(id => seen.delete(id));
        }
    }

    function update(replies, notify) {
        unread = replies.filter(reply => !seen.has(reply.id));
        showCount();
        markViewed();
        const newest = unread[0];
        const arrived = newest && latest !== undefined && newest.id > latest;
        latest = Math.max(latest || 0, newest?.id || 0);
        if (!notify || !arrived) return;
        if (dialog.open) {
            const thread = content.querySelector('[data-thread]');
            if (!loading && (!thread || Number(thread.dataset.thread) === newest.ticket)) {
                load(thread?.dataset.thread, true);
            }
            return;
        }
        const problem = document.querySelector('#contest-context .problem-button[data-problem="' + newest.problem + '"]');
        if (!problem) return;
        dismiss();
        notice.dataset.ticket = newest.ticket;
        notice.querySelector('[data-label]').textContent = problem.querySelector('b').textContent;
        notice.querySelector('small').textContent = problem.querySelector('.problem-name').textContent;
        notice.hidden = false;
        timeout = setTimeout(dismiss, 7500);
    }

    $(button).on('ticket:updates', (_, replies) => update(replies, true));
    document.addEventListener('visibilitychange', markViewed);
    window.addEventListener('content:ready', markViewed);

    async function load(ticket, refresh = false, form = null) {
        if (loading) return;
        dismiss();
        error.hidden = true;
        if (!dialog.open) {
            content.textContent = dialog.dataset.loading;
            dialog.showModal();
        }
        const send = form?.querySelector('[type=submit]');
        const label = send?.textContent;
        if (send) {
            send.textContent = send.dataset.sending;
            form.inert = true;
        }
        const request = $.ajax({
            url: button.dataset.url + (ticket ? '?ticket=' + ticket : ''),
            method: form ? 'POST' : 'GET', dataType: 'json',
            data: form ? $(form).serialize() : undefined,
        });
        loading = request;
        try {
            const result = await request;
            if (loading !== request || !dialog.open) return;
            const next = document.createElement('template');
            next.innerHTML = result.html;
            if (refresh && ticket) {
                // Keep a follow-up draft and its selection intact during polling.
                content.querySelector('[data-thread]').replaceWith(next.content.querySelector('[data-thread]'));
            } else {
                content.replaceChildren(next.content);
                dialog.focus({preventScroll: true});
            }
            register_time($(content).find('.time-with-rel'));
            renderKatex(content);
            if (ticket) {
                const first = result.replies.findLast(r => r.ticket === Number(ticket) && !seen.has(r.id));
                const message = first && content.querySelector('[data-message="' + first.message + '"]');
                if (!refresh || !content.querySelector('form:not([hidden])')) {
                    dialog.scrollTop = message ? message.offsetTop - content.querySelector('.inbox-heading').offsetHeight : dialog.scrollHeight;
                }
            } else dialog.scrollTop = 0;
            update(result.replies, false);
        } catch (xhr) {
            if (loading !== request || !dialog.open) return;
            if (!content.children.length) content.textContent = '';
            error.textContent = xhr.responseJSON?.errors?.body?.[0] ||
                (form ? dialog.dataset.sendError : dialog.dataset.error);
            error.hidden = false;
            error.scrollIntoView({block: 'nearest'});
        } finally {
            if (loading === request) loading = null;
            if (send) {
                form.inert = false;
                send.textContent = label;
            }
        }
    }

    button.onclick = () => load();
    notice.querySelector('[data-close]').onclick = dismiss;
    notice.querySelector('.view-reply').onclick = () => load(notice.dataset.ticket);
    dialog.querySelector('[data-close]').onclick = () => dialog.close();
    dialog.onclose = () => {
        if (dialog.open) return;
        loading = null;
        content.replaceChildren();
        button.focus({preventScroll: true});
    };
    content.onclick = event => {
        const target = event.target.closest('button');
        if (!target) return;
        if (target.hasAttribute('data-back')) load();
        if (target.dataset.ticket) load(target.dataset.ticket);
        if (target.matches('[data-reply], [data-cancel]')) {
            const form = content.querySelector('form');
            error.hidden = true;
            form.hidden = target.hasAttribute('data-cancel');
            content.querySelector('.inbox-footer').hidden = !form.hidden;
            if (form.hidden) content.querySelector('[data-reply]').focus();
            else form.elements.body.focus();
        }
    };
    content.onsubmit = event => {
        event.preventDefault();
        load(content.querySelector('[data-thread]').dataset.thread, false, event.target);
    };
})();
