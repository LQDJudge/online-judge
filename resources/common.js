// IE 8
if (!Array.prototype.indexOf) {
    Array.prototype.indexOf = function (obj) {
        for (var i = 0; i < this.length; i++) {
            if (this[i] == obj) {
                return i;
            }
        }
        return -1;
    }
}

if (!String.prototype.startsWith) {
    String.prototype.startsWith = function (searchString, position) {
        return this.substr(position || 0, searchString.length) === searchString;
    };
}

if (!String.prototype.endsWith) {
    String.prototype.endsWith = function (searchString, position) {
        var subjectString = this.toString();
        if (typeof position !== 'number' || !isFinite(position) || Math.floor(position) !== position || position > subjectString.length) {
            position = subjectString.length;
        }
        position -= searchString.length;
        var lastIndex = subjectString.lastIndexOf(searchString, position);
        return lastIndex !== -1 && lastIndex === position;
    };
}


// Match the default format_points filter for scores updated without a page load.
var formatPoints = new Intl.NumberFormat(document.documentElement.lang || 'en', {
    maximumFractionDigits: 2, useGrouping: false
}).format;

function register_all_toggles() {
    if (window._toggleInitialized) return;
    window._toggleInitialized = true;

    $(document).on('click', '.toggle', function() {
        var $link = $(this);
        var toggled = $link.next('.toggled');
        if (toggled.is(':visible')) {
            toggled.hide(400);
            $link.removeClass('open').addClass('closed');
        } else {
            toggled.show(400);
            $link.addClass('open').removeClass('closed');
        }
    });
}

function featureTest(property, value, noPrefixes) {
    var prop = property + ':',
        el = document.createElement('test'),
        mStyle = el.style;

    if (!noPrefixes) {
        mStyle.cssText = prop + ['-webkit-', '-moz-', '-ms-', '-o-', ''].join(value + ';' + prop) + value + ';';
    } else {
        mStyle.cssText = prop + value;
    }
    return !!mStyle[property];
}

if (!Date.now) {
    Date.now = function () {
        return new Date().getTime();
    };
}

function count_down(label) {
    var end_time = new Date(label.attr('data-secs').replace(' ', 'T'));

    function format(num) {
        var s = "0" + num;
        return s.substr(s.length - 2);
    }

    function tick() {
        var time = Math.max(0, Math.round((end_time - Date.now()) / 1000));
        if (time <= 0) {
            clearInterval(timer);
            setTimeout(function() {
                window.location.reload();
            }, 2000);
        }
        var d = Math.floor(time / 86400);
        var h = Math.floor(time % 86400 / 3600);
        var m = Math.floor(time % 3600 / 60);
        var s = time % 60;
        if (d > 0)
            label.text(npgettext('time format with day', '%d day %h:%m:%s', '%d days %h:%m:%s', d)
                .replace('%d', d).replace('%h', format(h)).replace('%m', format(m)).replace('%s', format(s)));
        else
            label.text(pgettext('time format without day', '%h:%m:%s')
                .replace('%h', format(h)).replace('%m', format(m)).replace('%s', format(s)));
    }
    var timer = setInterval(tick, 1000);
    tick();
}

// One clock for the page. Replacing a chat log (or a list via AJAX) must
// not leave timers and window event handlers holding its old nodes alive.
var register_time = (function () {
    var times = new WeakMap();
    var timer;

    function update(node, now) {
        var item = times.get(node);
        if (!item) return false;
        if (now.diff(item.time, 'hours') > item.limit) {
            node.textContent = item.absolute;
            times.delete(node);
            return false;
        }
        var text = item.format.replace('{time}', item.time.from(now));
        if (node.textContent !== text) node.textContent = text;
        return true;
    }

    function tick() {
        clearTimeout(timer);
        timer = null;
        if (document.hidden) return;
        var now = moment(), active = false;
        document.querySelectorAll('.time-with-rel').forEach(function (node) {
            if (update(node, now)) active = true;
        });
        if (active) timer = setTimeout(tick, 10000);
    }

    document.addEventListener('visibilitychange', tick);

    return function (elems, limit) {
        if (!elems.length) return;
        var now = moment();
        elems.each(function () {
            if (times.has(this)) return;
            times.set(this, {
                time: moment(this.getAttribute('data-iso')),
                format: this.getAttribute('data-format'),
                absolute: this.textContent,
                limit: 'limit_time' in window ? window.limit_time : (limit || 300 * 24)
            });
            if (update(this, now) && !timer && !document.hidden) {
                timer = setTimeout(tick, 10000);
            }
        });
    };
})();

window.notification_template = {
    icon: '/logo.svg'
};
window.notification_timeout = 5000;

window.notify = function (type, title, data, timeout) {
    if (localStorage[type + '_notification'] != 'true') return;
    var template = window[type + '_notification_template'] || window.notification_template;
    var data = (typeof data !== 'undefined' ? $.extend({}, template, data) : template);
    var object = new Notification(title, data);
    if (typeof timeout === 'undefined')
        timeout = window.notification_timeout;
    if (timeout)
        setTimeout(function () {
            object.close();
        }, timeout);
    return object;
};

window.register_notify = function (type, options) {
    if (typeof options === 'undefined')
        options = {};

    function status_change() {
        if ('change' in options)
            options.change(localStorage[key] == 'true');
    }

    var key = type + '_notification';
    if ('Notification' in window) {
        if (!(key in localStorage) || Notification.permission !== 'granted')
            localStorage[key] = 'false';

        if ('$checkbox' in options) {
            options.$checkbox.change(function () {
                var status = $(this).is(':checked');
                if (status) {
                    if (Notification.permission === 'granted') {
                        localStorage[key] = 'true';
                        notify(type, 'Notification enabled!');
                        status_change();
                    } else
                        Notification.requestPermission(function (permission) {
                            if (permission === 'granted') {
                                localStorage[key] = 'true';
                                notify(type, 'Notification enabled!');
                            } else localStorage[key] = 'false';
                            status_change();
                        });
                } else {
                    localStorage[key] = 'false';
                    status_change();
                }
            }).prop('checked', localStorage[key] == 'true');
        }

        $(window).on('storage', function (e) {
            e = e.originalEvent;
            if (e.key === key) {
                if ('$checkbox' in options)
                    options.$checkbox.prop('checked', e.newValue == 'true');
                status_change();
            }
        });
    } else {
        if ('$checkbox' in options) options.$checkbox.hide();
        localStorage[key] = 'false';
    }
    status_change();
};

// A partial page change can replace the sidebar while keeping the contest bar.
let contestPoll;
function registerContestUpdates() {
    const target = document.querySelector('.left-sidebar[data-updates]') ||
        document.querySelector('#contest-context[data-updates]');
    const url = target?.dataset.updates;
    if (contestPoll && contestPoll.url === url) {
        contestPoll.showUnread();
        return;
    }
    if (contestPoll) clearInterval(contestPoll.timer);
    contestPoll = null;
    if (!url) return;

    const poll = {url, latest: 0, seen: 0, showUnread};
    try { poll.seen = Number(sessionStorage.getItem(url)) || 0; } catch (_) {}
    contestPoll = poll;
    function showUnread() {
        // Opening Updates marks the rendered messages as read, even between polls.
        const list = document.querySelector('.contest-clarifications');
        if (list) {
            for (const item of list.querySelectorAll('[data-update-id]')) {
                poll.seen = Math.max(poll.seen, Number(item.dataset.updateId));
            }
            try { sessionStorage.setItem(url, poll.seen); } catch (_) {}
        }
        for (const nav of document.querySelectorAll('.left-sidebar[data-updates], #contest-context[data-updates]')) {
            if (nav.dataset.updates === url) {
                nav.querySelector('#clarifications-tab, .context-notices')?.classList.toggle('recent-notice', !list && poll.latest > poll.seen);
            }
        }
    }
    showUnread();
    async function get_clarifications() {
        if (poll.busy) return;
        poll.busy = true;
        try {
            const inbox = document.querySelector('#my-tickets');
            const params = {latest: 1};
            if (inbox?.closest('nav').dataset.updates === url) params.tickets = 1;
            const {latest, replies} = await $.getJSON(url, params);
            if (poll !== contestPoll) return;
            if (replies) $(inbox).trigger('ticket:updates', [replies]);
            poll.latest = latest;
            const list = document.querySelector('.contest-clarifications');
            if (list && latest && !list.querySelector('[data-update-id="' + latest + '"]')) {
                const html = await $.get({url: location.href, headers: {'X-Contest-Navigation': '1'}});
                if (poll !== contestPoll || !list.isConnected) return;
                const next = new DOMParser().parseFromString(html, 'text/html').querySelector('.contest-clarifications');
                if (!next) return;
                // Keep previously expanded messages open when new notices arrive.
                for (const item of list.querySelectorAll('[data-update-id]')) {
                    next.querySelector('[data-update-id="' + item.dataset.updateId + '"]')?.replaceWith(item);
                }
                list.replaceWith(next);
                renderKatex(next);
                register_time($(next).find('.time-with-rel'));
            }
            showUnread();
        } catch (error) {
            // A transient error can wait for the next poll.
            if (error.status === 403 && contestPoll === poll) {
                clearInterval(poll.timer);
                contestPoll = null;
            }
        } finally {
            poll.busy = false;
        }
    }
    get_clarifications();
    poll.timer = setInterval(get_clarifications, 60000);
}

$.fn.textWidth = function () {
    var html_org = $(this).html();
    var html_calc = '<span style="white-space: nowrap;">' + html_org + '</span>';
    $(this).html(html_calc);
    var width = $(this).find('span:first').width();
    $(this).html(html_org);
    return width;
};

function registerPopper($trigger, $dropdown) {
    // Guard: check if elements exist
    if (!$trigger || !$trigger.length || !$dropdown || !$dropdown.length) {
        return;
    }

    // Guard: check if Popper is available
    if (typeof Popper === 'undefined') {
        console.warn('Popper.js not loaded, dropdown will not work');
        return;
    }

    // Prevent double initialization
    if ($trigger.data('popper-initialized')) {
        return;
    }
    $trigger.data('popper-initialized', true);

    const popper = Popper.createPopper($trigger[0], $dropdown[0], {
        placement: 'bottom-end',
        modifiers: [
            {
                name: 'offset',
                options: {
                    offset: [0, 8],
                },
            },
        ],
    });

    $trigger.on('click.popper', function(e) {
        e.stopPropagation();
        $dropdown.toggle();
        $trigger.attr('aria-expanded', $dropdown.is(':visible') ? 'true' : 'false');
        popper.update();
    });

    $dropdown.css("min-width", $trigger.width() + 'px');

    // Use namespaced event to prevent duplicate handlers
    var dropdownId = $dropdown.attr('id') || Math.random().toString(36).substr(2, 9);
    $(document).off('click.popper-' + dropdownId + ' touchend.popper-' + dropdownId)
        .on('click.popper-' + dropdownId + ' touchend.popper-' + dropdownId, function(e) {
            var target = $(e.target);
            if (target.closest($trigger).length === 0 && target.closest($dropdown).length === 0) {
                $dropdown.hide();
                $trigger.attr('aria-expanded', 'false');
            }
        });

    $trigger.on('keydown.popper', function(e) {
        if (e.key === 'Escape') {
            $dropdown.hide();
            $trigger.attr('aria-expanded', 'false').focus();
        }
    });
}

function populateCopyButton() {
    if (window._copyButtonInitialized) return;
    window._copyButtonInitialized = true;

    // Copy functionality for filename headers (only on copy button click)
    $(document).on('click.copy', '.highlight span.filename', function(e) {
        var rect = this.getBoundingClientRect();
        var clickX = e.clientX - rect.left;
        var clickY = e.clientY - rect.top;

        // Check if click is on the copy button area (right side of filename)
        var isCopyButtonArea = (clickX > rect.width - 60 && clickY > rect.height * 0.25 && clickY < rect.height * 0.75);

        if (isCopyButtonArea) {
            var codeElement = $(this).next('pre').find('code');
            if (codeElement.length === 0) {
                codeElement = $(this).next('pre');
            }

            var textToCopy = codeElement.text();
            copyToClipboard(textToCopy, this);
        }
    });

    // Copy functionality for code blocks without filename (click on copy button area)
    $(document).on('click.copy', '.content-description pre', function(e) {
        // Skip if this pre follows a visible filename header (handled above)
        var $filename = $(this).prev('.filename');
        if ($filename.length > 0 && $filename.is(':visible')) return;

        var rect = this.getBoundingClientRect();
        var clickX = e.clientX - rect.left;
        var clickY = e.clientY - rect.top;

        // Check if click is on the copy button (small area in top-right)
        var isButtonArea = (clickX > rect.width - 40 && clickY < 32);

        if (isButtonArea) {
            var codeElement = $(this).find('code');
            if (codeElement.length === 0) {
                codeElement = $(this);
            }

            var textToCopy = codeElement.text();
            copyToClipboard(textToCopy, this);
        }
    });
}

function initTabbedSets() {
    // Initialize any uninitialized tabbed sets
    $('.content-description .tabbed-set').not('[data-tabbed-init]').each(function() {
        var $set = $(this);
        $set.attr('data-tabbed-init', '1');
        var $labels = $set.find('.tabbed-labels label');
        var $blocks = $set.find('.tabbed-content .tabbed-block');

        // Activate first tab by default
        $labels.first().addClass('tabbed-label--active');
        $blocks.first().addClass('tabbed-block--active');
    });

    // Delegated click handler (set up once)
    if (!window._tabbedClickBound) {
        window._tabbedClickBound = true;

        $(document).on('click', '.tabbed-set .tabbed-labels label', function() {
            var $label = $(this);
            var $set = $label.closest('.tabbed-set');
            var $labels = $set.find('.tabbed-labels label');
            var $blocks = $set.find('.tabbed-content .tabbed-block');
            var $inputs = $set.find('> input[type="radio"]');
            var index = $labels.index($label);

            $labels.removeClass('tabbed-label--active');
            $blocks.removeClass('tabbed-block--active');
            $label.addClass('tabbed-label--active');
            $blocks.eq(index).addClass('tabbed-block--active');
            $inputs.eq(index).prop('checked', true);
        });
    }
}

// Observe DOM for dynamically added content (e.g., AJAX preview)
// Shared observer for all features that need re-init on dynamic content
function initDynamicContentObserver() {
    if (window._dynamicObserverBound) return;
    window._dynamicObserverBound = true;

    if (window.MutationObserver) {
        var _debounce = null;
        new MutationObserver(function() {
            if (_debounce) return;
            _debounce = setTimeout(function() {
                _debounce = null;
                initTabbedSets();
            }, 100);
        }).observe(document.body, { childList: true, subtree: true });
    }
}

function copyToClipboard(text, target) {
    // Use modern Clipboard API if available
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(function() {
            showCopyFeedback(target, 'Copied!');
        }).catch(function(err) {
            fallbackCopy(text, target);
        });
    } else {
        fallbackCopy(text, target);
    }
}

function fallbackCopy(text, target) {
    // Fallback for older browsers
    var textArea = document.createElement('textarea');
    textArea.value = text;
    textArea.style.position = 'fixed';
    textArea.style.left = '-999999px';
    textArea.style.top = '-999999px';
    document.body.appendChild(textArea);
    textArea.focus();
    textArea.select();
    
    try {
        document.execCommand('copy');
        showCopyFeedback(target, 'Copied!');
    } catch (err) {
        showCopyFeedback(target, 'Copy failed');
    }
    
    document.body.removeChild(textArea);
}

function showCopyFeedback(target, message) {
    var $target = $(target);
    var container = $target.closest('pre, .filename');
    var copyButtonTop;
    var copyButtonRight;

    if (container.length) {
        var containerRect = container[0].getBoundingClientRect();
        copyButtonTop = containerRect.top + (container.hasClass('filename') ? container.height() / 2 : 8);
        copyButtonRight = containerRect.right - 12;
    } else {
        var targetRect = $target[0].getBoundingClientRect();
        copyButtonTop = targetRect.top + targetRect.height / 2;
        copyButtonRight = targetRect.right;
    }
    
    // Create a temporary feedback element positioned fixed to viewport
    var feedback = $('<div>', {
        class: 'copy-feedback',
        text: message
    }).css({
        position: 'fixed',
        top: copyButtonTop + 25 + 'px', // Position below the copy button
        left: copyButtonRight - 45 + 'px', // Align with copy button, adjust for tooltip width
        background: 'rgba(0, 0, 0, 0.9)',
        color: '#fff',
        padding: '6px 12px',
        borderRadius: '6px',
        fontSize: '12px',
        fontFamily: 'system-ui, sans-serif',
        zIndex: '10000', // Higher z-index to appear above everything
        pointerEvents: 'none',
        transform: 'translateY(-10px)',
        opacity: '0',
        transition: 'all 0.3s ease',
        whiteSpace: 'nowrap',
        boxShadow: '0 2px 8px rgba(0, 0, 0, 0.2)',
        maxWidth: '120px',
        textAlign: 'center'
    });

    
    // Append to body to avoid affecting parent containers
    $('body').append(feedback);
    
    // Check if tooltip would go off-screen and adjust position
    var feedbackRect = feedback[0].getBoundingClientRect();
    if (feedbackRect.right > window.innerWidth) {
        feedback.css('left', (window.innerWidth - feedbackRect.width - 10) + 'px');
    }
    if (feedbackRect.left < 0) {
        feedback.css('left', '10px');
    }
    if (feedbackRect.bottom > window.innerHeight) {
        feedback.css('top', (copyButtonTop - 45) + 'px'); // Show above instead
    }
    
    // Animate in
    setTimeout(function() {
        feedback.css({
            opacity: '1',
            transform: 'translateY(0)'
        });
    }, 10);
    
    // Remove after delay
    setTimeout(function() {
        feedback.css({
            opacity: '0',
            transform: 'translateY(-10px)'
        });
        setTimeout(function() {
            feedback.remove();
        }, 300);
    }, 1500);
}

/**
 * Upload a PageDown image blob. Uses presigned object-storage uploads when
 * available, then falls back to the legacy Django upload endpoint.
 */
function uploadPagedownImage(blob) {
    const filename = blob.name || 'image.png';
    const contentType = blob.type || 'application/octet-stream';
    const fileSize = blob.size;
    const csrfToken = $.cookie('csrftoken');

    const fallbackLocal = function () {
        const formData = new FormData();
        formData.append('image', blob);
        return fetch('/pagedown/image-upload/', {
            method: 'POST',
            body: formData,
            headers: csrfToken ? { 'X-CSRFToken': csrfToken } : {}
        })
            .then(function (response) {
                return response.json();
            })
            .then(function (response) {
                if (response && response.url) return response.url;
                throw new Error((response && response.error) || 'Upload failed');
            });
    };

    return fetch('/api/upload/pagedown/', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken
        },
        body: JSON.stringify({
            filename: filename,
            content_type: contentType,
            file_size: fileSize
        })
    })
        .then(function (response) {
            if (!response.ok) throw new Error('Upload configuration failed');
            return response.json();
        })
        .then(function (config) {
            if (config.storage_type !== 's3') return fallbackLocal();
            return fetch(config.upload_url, {
                method: config.method || 'PUT',
                headers: { 'Content-Type': config.content_type || contentType },
                body: blob
            }).then(function (response) {
                if (!response.ok) throw new Error('Direct upload failed');
                return config.file_url;
            });
        })
        .catch(function () {
            return fallbackLocal();
        });
}

/**
 * Register clipboard image paste handler for simple textareas.
 * Note: For full PageDown editors, use MarkdownEditor class instead,
 * which handles clipboard paste internally.
 */
function register_copy_clipboard($elements, callback) {
    $elements.on('paste', function(event) {
        const items = (event.clipboardData || event.originalEvent.clipboardData).items;
        const textarea = this;
        const $textarea = $(textarea);
        for (const index in items) {
            const item = items[index];
            if (item.kind === 'file' && item.type.indexOf('image') !== -1) {
                const blob = item.getAsFile();
                $textarea.prop('disabled', true);

                uploadPagedownImage(blob)
                    .then(function (imageUrl) {
                        let currentMarkdown = $textarea.val();
                        const markdownImageText = '![](' + imageUrl + ')';
                        if (currentMarkdown) currentMarkdown += "\n";
                        currentMarkdown += markdownImageText;
                        $textarea.val(currentMarkdown);
                        callback?.();
                    })
                    .catch(function () {
                        alert('There was an error uploading the image.');
                    })
                    .finally(function () {
                        $textarea.prop('disabled', false).focus();
                    });

                // We only handle the first image in the clipboard data
                break;
            }
        }
    });
}

function activateBlogBoxOnClick() {
    function expandBlogBox($box) {
        $box.children('.blog-description').css('max-height', 'fit-content');
        $box.removeClass('pre-expand-blog');
        $box.find('.show-more').attr('aria-expanded', 'true').hide();
    }

    $('.blog-description').on('click', function (e) {
        if ($(e.target).closest('a, button, select, input, textarea').length) {
            return;
        }
        var $description = $(this);
        var max_height = $description.css('max-height');
        if (max_height !== 'fit-content') {
            expandBlogBox($description.closest('.blog-box'));
        }
    });

    $('.show-more').on('click', function () {
        expandBlogBox($(this).closest('.blog-box'));
    });

    $('.blog-box').each(function () {
        var $precontent = $(this).children('.blog-description').height();
        var $content = $(this).children().children('.content-description').height();
        if ($content == undefined) {
            $content = $(this).children().children('.md-typeset').height()
        }
        if ($content > $precontent - 30) {
            $(this).addClass('pre-expand-blog');
        } else {
            $(this).children().children('.show-more').hide();
        }
    });
}

function initSideboxTabs() {
    $('.sidebox-tabs').each(function () {
        var $tablist = $(this);
        if ($tablist.data('sidebox-tabs-ready')) return;
        $tablist.data('sidebox-tabs-ready', true);

        var $tabs = $tablist.find('[role="tab"]');

        function activateTab($tab, shouldFocus) {
            var panelId = $tab.data('sidebox-panel');
            var $card = $tab.closest('.tabbed-sidebox');

            $tabs.removeClass('active').attr({'aria-selected': 'false', 'tabindex': '-1'});
            $tab.addClass('active').attr({'aria-selected': 'true', 'tabindex': '0'});
            $card.find('.sidebox-tab-panel').prop('hidden', true);
            $card.find('#' + panelId).prop('hidden', false);

            if (shouldFocus) $tab.trigger('focus');
        }

        $tabs.on('click', function () {
            activateTab($(this), false);
        });

        $tabs.on('keydown', function (event) {
            var currentIndex = $tabs.index(this);
            var nextIndex;

            if (event.key === 'ArrowRight') nextIndex = (currentIndex + 1) % $tabs.length;
            else if (event.key === 'ArrowLeft') nextIndex = (currentIndex - 1 + $tabs.length) % $tabs.length;
            else if (event.key === 'Home') nextIndex = 0;
            else if (event.key === 'End') nextIndex = $tabs.length - 1;
            else return;

            event.preventDefault();
            activateTab($tabs.eq(nextIndex), true);
        });
    });
}

function changeTabParameter(newTab) {
    const url = new URL(window.location);
    const searchParams = new URLSearchParams(url.search);
    searchParams.set('tab', newTab);
    searchParams.delete('page');
    url.search = searchParams.toString();
    return url.href;
}

function submitFormWithParams($form, method) {
    const currentUrl = new URL(window.location.href);
    const searchParams = new URLSearchParams(currentUrl.search);
    const formData = $form.serialize();

    const params = new URLSearchParams(formData);

    if (searchParams.has('tab')) {
        params.set('tab', searchParams.get('tab'));
    }

    const fullUrl = currentUrl.pathname + '?' + params.toString();

    if (method === "GET") {
        window.location.href = fullUrl;
    }
    else {
        var $formToSubmit = $('<form>')
            .attr('action', fullUrl)
            .attr('method', 'POST')
            .appendTo('body');

        $formToSubmit.append($('<input>').attr({
            type: 'hidden',
            name: 'csrfmiddlewaretoken',
            value: $.cookie('csrftoken')
        }));

        $formToSubmit.submit();
    }
}

function initPagedown(maxRetries=5) {
    // There's a race condition so we want to retry several times
    let attempts = 0;

    function tryInit() {
        try {
            // make sure pagedown_init.js was loaded
            if ('DjangoPagedown' in window) {
                DjangoPagedown.init();
            } else if (attempts < maxRetries) {
                attempts++;
                setTimeout(tryInit, 1000);
            }
        } catch (error) {
            // this may happen if Markdown.xyz.js was not loaded
            if (attempts < maxRetries) {
                attempts++;
                setTimeout(tryInit, 1000);
            }
        }
    }

    setTimeout(tryInit, 100);
}

function navigateTo(url, reload_container, force_new_page=false) {
    if (url === '#') return;
    if (force_new_page) {
        window.location.href = url;
        return;
    }

    if (!reload_container || !$(reload_container).length) {
       reload_container = "#content";
    }

    if (window.currentRequest) {
        window.currentRequest.abort();
    }

    $(window).off("scroll");

    window.dispatchEvent(new Event('content:leave'));
    replaceLoadingPage(reload_container);

    const toUpdateElementsBeforeContent = [
        "#nav-container",
        "#media",
        ".left-sidebar",
        "#bodyend",
    ];

    // Abort the actual jQuery request if the user changes tabs again.
    const currentPage = document.getElementById('page-container');
    window.currentRequest = $.ajax({
        url: url,
        headers: currentPage?.dataset.participation ? {'X-Contest-Navigation': '1'} : {},
        method: 'GET',
        dataType: 'html',
        success: function (data) {
            let reload_content = $(data).find(reload_container).first();
            if (!reload_content.length) {
                reload_container = "#content";
                reload_content = $(data).find(reload_container).first();
            }

            if (reload_content.length) {
                // Partial navigation must also drop the previous page's layout
                // classes, just as a full document load would.
                const nextDocument = new DOMParser().parseFromString(data, 'text/html');
                const nextPage = nextDocument.getElementById('page-container');
                // A join, exit or change of participation needs a fresh navbar and deadline.
                if (currentPage?.dataset.participation !== nextPage?.dataset.participation) {
                    window.location.href = url;
                    return;
                }
                if (nextPage && currentPage) {
                    currentPage.className = nextPage.className;
                }
                window.history.pushState("", "", url);
                $(window).scrollTop(0);
                $("#loading-bar").stop(true, true);
                $("#loading-bar").hide().css({ width: 0});
                
                for (let elem of toUpdateElementsBeforeContent) {
                    $(elem).replaceWith($(data).find(elem).first());
                }

                $(reload_container).replaceWith(reload_content);
                window.dispatchEvent(new Event('content:ready'));
                $("#js_media").replaceWith($(data).find("#js_media").first());

                $(document).prop('title', $(data).filter('title').text());
                renderKatex($(reload_container)[0]);
                initPagedown();
                onWindowReady();
                registerNavList();
                $('.xdsoft_datetimepicker').hide();
            } else {
                window.location.href = url;
            }
        },
        error: function (xhr, status, error) {
            if (status !== 'abort') { // Ignore aborted requests
                window.location.href = url;
            }
        }
    });
}

function isEligibleLinkToRegister($e) {
    if ($e.attr('target') === '_blank') {
        return false;
    }
    if ($e.data('initialized_navigation')) {
        return false;
    }
    const href = $e.attr('href');
    if (!href) return false;
    return (
        href.startsWith('http')
        || href.startsWith('/')
        || href.startsWith('#')
        || href.startsWith('?')
    );
};

function replaceLoadingPage(reload_container) {
    const loadingPage = `
<div style="height: 80vh; margin: 0; display: flex; align-items: center; justify-content: center; width: 100%; font-size: xx-large;">
    <i class="fa fa-spinner fa-pulse"></i>
</div>
    `;
    $(reload_container).fadeOut(100, function() {
        $(this).html(loadingPage).fadeIn(100);
    });
}

function registerNavigation() {
    const containerMap = {
        '.left-sidebar-item': '.middle-right-content',
        '.pagination li a': '.middle-content',
        '.contest-status-tabs li a': '.middle-right-content',
        '.tabs li a': '.middle-content',
        '#control-panel a': '.middle-content',
    };

    $.each(containerMap, function(selector, target) {
        $(selector).each(function() {
            const href = $(this).attr('href');
            const force_new_page = $(this).data('force_new_page');

            if (isEligibleLinkToRegister($(this))) {
                $(this).data('initialized_navigation', true);

                $(this).on('click', function(e) {
                    e.preventDefault();
                    let containerSelector = null;
                    for (let key in containerMap) {
                        if ($(this).is(key)) {
                            containerSelector = containerMap[key];
                            break;
                        }
                    }
                    navigateTo(href, containerSelector, force_new_page);
                });
            }
        });
    });
}

function onWindowReady() {
    registerContestUpdates();
    // Mobile management navigation scrolls horizontally. Keep its current item visible.
    function centerCurrentItem() {
        const currentItem = document.querySelector('.left-sidebar-item.active');
        if (!currentItem) return;
        const menu = currentItem.parentElement;
        if (menu.scrollWidth > menu.clientWidth) {
            const itemLeft = currentItem.getBoundingClientRect().left - menu.getBoundingClientRect().left + menu.scrollLeft;
            menu.scrollLeft = itemLeft - (menu.clientWidth - currentItem.offsetWidth) / 2;
        }
    }

    centerCurrentItem();
    $(window).off('resize.sidebar').on('resize.sidebar', centerCurrentItem);

    // http://stackoverflow.com/a/1060034/1090657
    var hidden = 'hidden';

    // Standards:
    if (hidden in document)
        document.addEventListener('visibilitychange', onchange);
    else if ((hidden = 'mozHidden') in document)
        document.addEventListener('mozvisibilitychange', onchange);
    else if ((hidden = 'webkitHidden') in document)
        document.addEventListener('webkitvisibilitychange', onchange);
    else if ((hidden = 'msHidden') in document)
        document.addEventListener('msvisibilitychange', onchange);
    // IE 9 and lower:
    else if ('onfocusin' in document)
        document.onfocusin = document.onfocusout = onchange;
    // All others:
    else
        window.onpageshow = window.onpagehide
            = window.onfocus = window.onblur = onchange;

    function onchange(evt) {
        var v = 'window-visible', h = 'window-hidden', evtMap = {
            focus: v, focusin: v, pageshow: v, blur: h, focusout: h, pagehide: h
        };

        evt = evt || window.event;
        if (evt.type in evtMap)
            document.body.className = evtMap[evt.type];
        else
            document.body.className = this[hidden] ? 'window-hidden' : 'window-visible';

        if ('$' in window)
            $(window).trigger('dmoj:' + document.body.className);
    }

    $('.tabs').each(function () {
        var $this = $(this), $h2 = $(this).find('h2'), $ul = $(this).find('ul');
        if (!$h2.length) return;
        var cutoff = ($h2.textWidth() || 400) + 20, handler;
        $ul.children().each(function () {
            cutoff += $(this).width();
        });
        $(window).resize(handler = function () {
            $this.toggleClass('tabs-no-flex', $this.width() < cutoff);
        });
        handler();
    });

    // set the initial state (but only if browser supports the Page Visibility API)
    if (document[hidden] !== undefined)
        onchange({type: document[hidden] ? 'blur' : 'focus'});

    $("a.close").click(function () {
        var $closer = $(this);
        $closer.parent().fadeOut(200);
    });

    register_time($('.time-with-rel'));

    if (typeof window.orientation !== 'undefined') {
        $(window).resize(function () {
            var width = Math.max(document.documentElement.clientWidth, window.innerWidth || 0);
            // $('#viewport').attr('content', width > 480 ? 'initial-scale=1' : 'width=480');
        });
    }

    $.ajaxSetup({
        beforeSend: function (xhr, settings) {
            if (!(/^(GET|HEAD|OPTIONS|TRACE)$/.test(settings.type)) && !this.crossDomain)
                xhr.setRequestHeader('X-CSRFToken', $.cookie('csrftoken'));
        }
    });

    $('form:not([data-editor-run])').submit(function (evt) {
        // Only lock the submitting form. The editor manages its own async requests.
        $(this).find("input[type='submit']").prop('disabled', true);
    });

    $('.lang-dropdown-item').click(function() {
        $('select[name="language"]').val($(this).attr('value'));
        $('#form-lang').submit();
    })
    $('#logout').on('click', () => $('#logout-form').submit());

    populateCopyButton();
    initTabbedSets();
    initDynamicContentObserver();

    $('a').click(function() {
        // Opening or closing a dialog keeps the current page in place.
        var reviewDialog = document.getElementById('review-start-dialog');
        if (this.getAttribute('aria-haspopup') === 'dialog' ||
            (this.hasAttribute('data-review-start') && reviewDialog &&
                typeof reviewDialog.showModal === 'function') ||
                (this.hasAttribute('data-review-close-link') && this.closest('dialog'))) {
            return;
        }
        var href = $(this).attr('href');
        var target = $(this).attr('target');
        if (!href || href === '#' || href.startsWith("javascript") || this.closest('#editor-tabs, #open-editor') ||
            $(this).attr("data-featherlight") ||
            target === "_blank" ||
            href.startsWith("#")
        ) {
            return;
        }

        $("#loading-bar").show();
        $("#loading-bar").animate({ width: "100%" }, 2000, function() {
            $(this).stop(true, true);
            $(this).hide().css({ width: 0});
        });
    });

    $('.errorlist').each(function() {
        var errorList = $(this);
        errorList.nextAll('input, select, textarea').first().after(errorList);
    });
    register_all_toggles();
    activateBlogBoxOnClick();
    initSideboxTabs();
    registerNavigation();
    registerPopper($('#nav-lang-icon'), $('#lang-dropdown'));
    registerPopper($('#user-links'), $('#userlink_dropdown'));
}

function registerNavList() {
    var $nav_list = $('#nav-list');
    $('#navicon').click(function (event) {
        event.stopPropagation();
        $nav_list.toggle();
        if ($nav_list.is(':hidden'))
            $(this).blur().removeClass('hover');
        else {
            $(this).addClass('hover');
            $nav_list.find('li ul').css('left', $('#nav-list').width()).hide();
        }
    }).hover(function () {
        $(this).addClass('hover');
    }, function () {
        $(this).removeClass('hover');
    });

    $nav_list.find('li a .nav-expand').click(function (event) {
        event.preventDefault();
        $(this).parent().siblings('ul').css('display', 'block');
    });

    $nav_list.find('li a').each(function () {
        if (!$(this).siblings('ul').length)
            return;
        $(this).on('contextmenu', function (event) {
            event.preventDefault();
        }).on('taphold', function () {
            $(this).siblings('ul').css('display', 'block');
        });
    });

    $nav_list.click(function (event) {
        event.stopPropagation();
    });

    $('html').click(function () {
        $nav_list.hide();
    });
}

$(function() {
    if (typeof window.currentRequest === 'undefined') {
        window.currentRequest = null;
    }
    onWindowReady();
    registerNavList();
   
    window.addEventListener('popstate', (e) => {
        const workspace = document.getElementById('problem-workspace');
        if (workspace && e.state?.problem === workspace.dataset.problem &&
            workspace.querySelector('#editorial-tab') && ['statement', 'editorial'].includes(e.state.problemTab)) {
            $(workspace).trigger('workspace:restore', [e.state.problemTab]);
            return;
        }
        window.location.href = e.currentTarget.location.href;
    });
});
