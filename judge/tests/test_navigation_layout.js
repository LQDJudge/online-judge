const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../resources/common.js'), 'utf8');
const navigateSource = source.slice(source.indexOf('function navigateTo('),
    source.indexOf('function isEligibleLinkToRegister('));

function setup({initial = 'column-layout soft-listing-page', next = 'column-layout',
    missingFrame = false, missingContent = false} = {}) {
    const currentPage = {className: initial, dataset: {}};
    const html = '<html><body>destination page</body></html>';
    const phases = [];
    const window = {dispatchEvent() {}, location: {href: '/old'}, history: {pushState() {}}};
    const document = {getElementById: id => id === 'page-container' ? currentPage : null};
    function collection(selector, incoming = false) {
        return {
            0: {},
            length: incoming && missingContent && selector === '.middle-right-content' ? 0 : 1,
            first() { return this; },
            find(child) { return collection(child, true); },
            filter() { return this; },
            text() { return 'Destination'; },
            replaceWith() {
                if (selector === '#js_media') phases.push(currentPage.className);
                return this;
            },
            off() { return this; },
            scrollTop() { return this; },
            stop() { return this; },
            hide() { return this; },
            css() { return this; },
            prop() { return this; },
        };
    }
    const $ = value => collection(value);
    $.ajax = options => options.success(html);
    class DOMParser {
        parseFromString(value, type) {
            assert.equal(value, html);
            assert.equal(type, 'text/html');
            return {getElementById: id => id === 'page-container' && !missingFrame
                ? {className: next, dataset: {}} : null};
        }
    }
    const context = {window, document, $, DOMParser, Event,
        replaceLoadingPage() {}, renderKatex() {}, initPagedown() {}, registerNavList() {},
        onWindowReady() { phases.push(currentPage.className); }};
    vm.runInNewContext(navigateSource, context);
    return {currentPage, phases, window,
        navigate: (force = false) => context.navigateTo('/course/test/edit/lessons', '.middle-right-content', force)};
}

test('Grades/Members to Lessons removes listing styles before page initialization', () => {
    const ui = setup();
    ui.navigate();
    assert.equal(ui.currentPage.className, 'column-layout');
    assert.deepEqual(ui.phases, ['column-layout', 'column-layout']);
});

test('returning to a listing restores its classes and clears old page-specific classes', () => {
    const ui = setup({initial: 'column-layout lesson-editor', next: 'column-layout soft-listing-page'});
    ui.navigate();
    assert.equal(ui.currentPage.className, 'column-layout soft-listing-page');
});

test('destinations can clear every frame class', () => {
    const ui = setup({next: ''});
    ui.navigate();
    assert.equal(ui.currentPage.className, '');
});

test('content fallback still synchronizes layout classes', () => {
    const ui = setup({missingContent: true});
    ui.navigate();
    assert.equal(ui.currentPage.className, 'column-layout');
});

test('responses without a page frame leave the existing frame alone', () => {
    const ui = setup({missingFrame: true});
    ui.navigate();
    assert.equal(ui.currentPage.className, 'column-layout soft-listing-page');
});

test('full navigation keeps its normal browser-loading path', () => {
    const ui = setup();
    ui.navigate(true);
    assert.equal(ui.window.location.href, '/course/test/edit/lessons');
    assert.deepEqual(ui.phases, []);
});

test('contest status tab navigation refreshes the filter form with the results', () => {
    const contestTab = {};
    const ordinaryTab = {};
    const destinations = [];
    const handlers = new Map();
    const selectorMatches = {
        '.contest-status-tabs li a': [contestTab],
        '.tabs li a': [contestTab, ordinaryTab],
    };
    function $(target) {
        if (typeof target === 'string') {
            return {each(callback) {
                for (const element of selectorMatches[target] || []) callback.call(element);
            }};
        }
        return {
            attr: () => '?tab=past',
            data(key, value) {
                if (arguments.length === 2) target[key] = value;
                return target[key];
            },
            is: selector => (selectorMatches[selector] || []).includes(target),
            on(event, handler) { handlers.set(target, handler); },
        };
    }
    $.each = (entries, callback) => {
        for (const [selector, target] of Object.entries(entries)) callback(selector, target);
    };
    const context = {$, navigateTo: (href, target) => destinations.push(target)};
    vm.runInNewContext(source.slice(source.indexOf('function isEligibleLinkToRegister('),
        source.indexOf('function onWindowReady(')), context);
    context.registerNavigation();
    for (const element of [contestTab, ordinaryTab]) {
        handlers.get(element).call(element, {preventDefault() {}});
    }
    assert.deepEqual(destinations, ['.middle-right-content', '.middle-content']);
});

test('partial navigation keeps one contest poll for announcements and private replies', async () => {
    const bar = {dataset: {updates: '/contest/round/clarification/ajax'}, querySelector: () => null};
    const inbox = {closest: () => bar};
    const document = {
        querySelector: selector => selector === '#my-tickets' ? inbox :
            selector === '#contest-context[data-updates]' ? bar : null,
        querySelectorAll: () => [bar],
    };
    const timers = [], polls = [], updates = [];
    const $ = target => ({trigger: (event, data) => updates.push([target, event, data])});
    $.getJSON = async (url, options) => {
        polls.push([url, options.latest, options.tickets]);
        return {latest: 2, replies: [{ticket: 42}]};
    };
    const context = {document, $, setInterval: fn => timers.push(fn)};
    vm.runInNewContext(source.slice(source.indexOf('let contestPoll;'), source.indexOf('$.fn.textWidth')), context);
    context.registerContestUpdates();
    await new Promise(resolve => setImmediate(resolve));
    context.registerContestUpdates();
    assert.equal(timers.length, 1);
    await timers[0]();
    assert.deepEqual(polls, [[bar.dataset.updates, 1, 1], [bar.dataset.updates, 1, 1]]);
    assert.equal(updates.length, 2);
    assert.equal(updates[1][0], inbox);
    assert.equal(updates[1][1], 'ticket:updates');
    assert.equal(updates[1][2][0][0].ticket, 42);
});
