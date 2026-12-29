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

    bar.querySelector('.contest-actions')?.addEventListener('click', event => {
        const link = event.target.closest('a');
        if (!link || event.button || event.ctrlKey || event.altKey || event.shiftKey || event.metaKey ||
            !document.getElementById('problem-workspace')) return;
        event.preventDefault();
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
    $('#panel-source').on('editor:progress', (_, attempts, policy) => {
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
    // The row stays measurable even when the picker is visible.
    function fit() {
        const wide = row.getBoundingClientRect().width <= slot.getBoundingClientRect().width;
        if (wide === slot.classList.contains('wide')) return;
        const focused = slot.contains(document.activeElement);
        picker.open = false;
        slot.classList.toggle('wide', wide);
        if (focused) (wide ? row.querySelector('[aria-current]') : summary).focus({preventScroll: true});
    }
    const observer = new ResizeObserver(fit);
    observer.observe(slot);
    observer.observe(row);
    fit();
    picker.addEventListener('toggle', () => {
        if (!picker.open) return;
        const active = picker.querySelector('[aria-current]');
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
