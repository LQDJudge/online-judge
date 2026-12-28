const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const resource = name => fs.readFileSync(path.join(__dirname, '../../resources', name), 'utf8');

// Let the tests deliver callbacks out of order, even after abort().
function request() {
    return {
        done(fn) { this.resolve = fn; return this; },
        fail(fn) { this.reject = fn; return this; },
        abort() { this.aborted = true; this.reject(this, 'abort'); },
    };
}

function setup() {
    const reads = [], requests = [], urls = [];
    const node = {
        length: 1, 0: {}, val: () => '',
        html(value) { this.content = value; return this; },
        empty() { this.content = ''; return this; },
    };
    for (const method of ['append', 'addClass', 'attr', 'removeAttr', 'remove', 'text', 'find', 'on', 'focus']) {
        node[method] = () => node;
    }
    const config = {room: {id: '1'}, user: {canChat: true}, urls: {chat: '/chat/'}, i18n: {}};
    const window = {location: {}, matchMedia: () => ({matches: false})};
    const context = {window, ChatConfig: config, jQuery: () => node, register_time() {},
        document: {createTextNode() {}}, history: {replaceState(a, b, url) { urls.push(url); }}};
    const source = resource('chat.js').replace('$(initChat);', 'ChatState.init(); ChatElements.init();');
    vm.runInNewContext(source, context);
    const app = window.ChatApp;
    for (const name of Object.keys(app.UI)) {
        if (name !== 'markRoomRead') app.UI[name] = () => {};
    }
    app.Utils.postProcessMessages = app.Utils.mergeConsecutiveMessages = () => {};
    app.Drafts.saveCurrent = app.Drafts.detachCurrent = app.Drafts.restoreCurrent = () => {};
    app.Messages.clearReplyBanner = () => {};
    app.API.getRoomState = app.API.getOrCreateRoom = () => {
        const xhr = request();
        requests.push(xhr);
        return xhr;
    };
    app.API.updateLastSeen = id => reads.push(id);
    app.WebSocket.receiver = {isConnected: () => true, channels: ['chat_room_2', 'chat_room_3']};
    const open = id => app.Events.loadKnownRoom(id, node);
    const response = id => ({room: {id}, user: {can_interact_room: true}, messages_html: 'room ' + id});
    return {app, reads, requests, urls, open, response, node};
}

test('a late success or failure cannot replace the last clicked room or mark another room read', () => {
    const {app, open, requests, reads, urls, response} = setup();
    open(2);
    open(3);
    assert.equal(requests[0].aborted, true);
    assert.equal(app.State.roomId, '3');
    assert.equal(app.Utils.isChatDisabled(), true);
    assert.deepEqual(reads, []);
    requests[1].resolve(response(3));
    requests[0].resolve(response(2));
    requests[0].reject(requests[0]);
    assert.equal(app.Utils.isChatDisabled(), false);
    assert.deepEqual(urls, ['/chat/3']);
    assert.deepEqual(reads, ['3']);
});

test('previews stay read-only, refresh on return and disappear on access denial', () => {
    const {app, open, requests, reads, response, node} = setup();
    open(2);
    requests[0].resolve(response(2));
    open(3);
    requests[1].resolve(response(3));
    open(2);
    assert.equal(node.content, 'room 2');
    assert.equal(app.Utils.isChatDisabled(), true);
    requests[2].status = 403;
    requests[2].reject(requests[2]);
    assert.equal(node.content, '');
    open(2);
    assert.equal(node.content, '');
    assert.deepEqual(reads, ['2', '3']);
});

test('an abandoned search and an obsolete mobile response do not open or read another room', () => {
    const {app, open, requests, reads, response} = setup();
    app.Events.loadRoom('other-user');
    open(3);
    requests[0].resolve({room: 2});
    assert.equal(requests.length, 2);
    app.Utils.isMobile = () => true;
    app.State.roomVisible = false;
    requests[1].resolve(response(3));
    assert.equal(app.State.roomId, '3');
    assert.deepEqual(reads, []);
});

test('a revocation during refresh clears the preview and prevents a late response from reopening it', () => {
    const {app, open, requests, reads, response, node} = setup();
    open(2);
    requests[0].resolve(response(2));
    open(3);
    open(2);
    assert.equal(node.content, 'room 2');
    app.WebSocket.handleMessage({room: 2, type: 'room_access_revoked'});
    assert.equal(node.content, '');
    assert.equal(requests[2].aborted, true);
    requests[2].resolve(response(2));
    assert.equal(app.State.roomReady, false);
    assert.deepEqual(reads, ['2']);
});

test('replacing a room shares one relative-time clock and stops it after the last timestamp leaves', () => {
    const source = resource('common.js');
    const timers = new Set();
    let nodes = [];
    const context = {
        window: {},
        document: {addEventListener() {}, querySelectorAll: () => nodes},
        moment: () => ({diff: () => 0, from: () => 'now'}),
        setTimeout(fn) { const timer = {fn}; timers.add(timer); return timer; },
        clearTimeout(timer) { timers.delete(timer); },
    };
    vm.runInNewContext(source.slice(source.indexOf('var register_time ='),
        source.indexOf('window.notification_template')), context);
    for (let i = 0; i < 25; i++) {
        nodes = [{getAttribute: () => '{time}', textContent: 'before'}];
        context.register_time({length: 1, each: fn => fn.call(nodes[0])});
        assert.equal(nodes[0].textContent, 'now');
        assert.equal(timers.size, 1);
    }
    nodes = [];
    [...timers][0].fn();
    assert.equal(timers.size, 0);
});

test('retry keeps successful images and sends pending files to the original room in pairs', async () => {
    const window = {};
    const requests = [];
    const context = {
        window, ChatConfig: {room: {}, urls: {uploadImage: '/chat/image/'}},
        FormData: class { append(key, value) { this[key] = value; } },
        $: {ajax({data}) {
            return new Promise((resolve, reject) => requests.push({data, resolve, reject}));
        }},
    };
    vm.runInNewContext(resource('chat-composer.js'), context);
    const draft = new window.ChatComposer({addEventListener() {}}, '42');
    const chips = ['a', 'b', 'c'].map(file => ({file, classList: {add() {}, remove() {}}}));
    draft.body = () => chips.map(chip => chip.uploaded).join(',');
    const first = draft.upload(chips);
    assert.equal(requests.length, 2);
    requests[1].reject(new Error('offline'));
    requests[0].resolve({url: 'A'});
    await assert.rejects(first, /offline/);
    context.ChatConfig.room.id = '99';
    const retry = draft.upload(chips);
    assert.deepEqual(requests.map(r => r.data.image), ['a', 'b', 'b', 'c']);
    assert.ok(requests.every(r => r.data.room === '42'));
    requests[3].resolve({url: 'C'});
    requests[2].resolve({url: 'B'});
    assert.equal(await retry, 'A,B,C');
});
