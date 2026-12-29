(() => {
    const bar = document.getElementById('contest-context');
    const clock = bar.querySelector('time');
    if (clock) {
        // Use the participation deadline, including individual time limits.
        const startCountdown = () => {
            const delay = Date.parse(clock.dateTime) - Date.now() - 6 * 3600000;
            if (delay > 0) setTimeout(startCountdown, Math.min(delay, 86400000));
            else count_down($(clock));
        };
        startCountdown();
    }

    // Use the same partial navigation for problem shortcuts, tabs and private questions.
    $(document).on('click', '#contest-context a, #contest-problems .contest-problem-name, .problem-help .ticket-link', event => {
        const link = event.currentTarget;
        if (event.isDefaultPrevented() || event.button || event.ctrlKey || event.altKey || event.shiftKey ||
            event.metaKey || !link.hasAttribute('href') || link.target || link.origin !== location.origin) return;
        event.preventDefault();
        const picker = bar.querySelector('details');
        if (picker) picker.open = false;
        if (link.href === location.href && window.currentRequest?.readyState !== 1) return;
        // A selected local file cannot be restored by the draft store.
        if (document.querySelector('#problem_submit input[type=file]')?.files.length) {
            window.open(link.href, '_blank', 'noopener');
            return;
        }
        navigateTo(link.getAttribute('href'), '#content');
    });

    const slot = bar.querySelector('.problem-slot');
    if (!slot) return;
    // Update both switchers on the editor's existing grading refresh.
    $(document).on('editor:progress', '#panel-source', (_, attempts, policy) => {
        const state = policy?.progress;
        if (!state || policy.context !== document.querySelector('#problem_submit [name=submission_context]')?.value) return;
        for (const link of slot.querySelectorAll('[aria-current]:not(.hidden-result)')) {
            link.classList.remove('solved', 'attempted');
            link.classList.add(state);
            const icon = link.querySelector('i') || document.createElement('i');
            icon.className = state === 'solved' ? 'fa fa-check' : 'fa fa-minus-circle';
            icon.setAttribute('aria-hidden', 'true');
            link.append(icon);
            link.title = link.dataset.name + ' · ' + slot.dataset[state];
            link.setAttribute('aria-label', link.title);
        }
    });

    const row = slot.querySelector('.problem-buttons');
    const picker = slot.querySelector('details');
    const summary = picker.querySelector('summary');
    const caption = summary.querySelector('span');
    const defaultCaption = caption.textContent;
    const buttons = Array.from(row.querySelectorAll('.problem-button'));
    function selectProblem() {
        const id = document.getElementById('problem-workspace')?.dataset.problem;
        const index = buttons.findIndex(button => button.dataset.problem === id);
        for (const link of slot.querySelectorAll('.problem-button')) {
            if (link.dataset.problem === id) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        }
        caption.textContent = index < 0 ? defaultCaption :
            buttons[index].querySelector('b').textContent + ' / ' + buttons.length;
        for (const arrow of slot.querySelectorAll('.jump > a')) {
            arrow.hidden = index < 0;
            const target = buttons[index + (arrow.rel === 'prev' ? -1 : 1)];
            if (index < 0 || !target) {
                arrow.removeAttribute('href');
                arrow.removeAttribute('title');
            } else {
                arrow.href = target.getAttribute('href');
                arrow.title = target.dataset.name;
            }
        }
    }
    window.addEventListener('content:ready', selectProblem);
    selectProblem();

    // The row stays measurable even when the picker is visible.
    function fit() {
        const wide = row.getBoundingClientRect().width <= slot.getBoundingClientRect().width;
        if (wide === slot.classList.contains('wide')) return;
        const focused = slot.contains(document.activeElement);
        picker.open = false;
        slot.classList.toggle('wide', wide);
        if (focused) {
            const target = wide ? (row.querySelector('[aria-current]') || row.firstElementChild) : summary;
            target.focus({preventScroll: true});
        }
    }
    const observer = new ResizeObserver(fit);
    observer.observe(slot);
    observer.observe(row);
    fit();
    picker.addEventListener('toggle', () => {
        if (!picker.open) return;
        const active = picker.querySelector('[aria-current]');
        if (!active) return;
        const list = active.parentNode;
        const visible = Math.floor(list.clientHeight / active.offsetHeight);
        list.scrollTop = active.offsetTop - Math.floor(visible / 2) * active.offsetHeight;
    });
    document.addEventListener('click', event => {
        if (!picker.contains(event.target)) picker.open = false;
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && picker.open) {
            picker.open = false;
            summary.focus();
        }
    });
})();
