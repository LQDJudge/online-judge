const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../resources/direct_upload.js'), 'utf8');

function setup(accept) {
    const calls = [];
    const confirmation = {requires_publication_confirmation: true, publication_confirmation_token: 'bound-token'};
    const context = {AbortController, setTimeout, clearTimeout, document: {readyState: 'complete', querySelectorAll() { return []; }},
        window: {confirmReviewSave: async () => accept},
        fetch: async (url, options) => {
            calls.push({url, options});
            return calls.length === 1 ? {status: 409, clone() { return {json: async () => confirmation}; }} : {status: 200};
        }};
    vm.createContext(context);
    vm.runInContext(source, context);
    return {calls, send: (options) => context.fetchWithReviewConfirmation('/save', options, 1000)};
}

test('direct-upload association retries the same file key after confirmed consent', async () => {
    const ui = setup(true);
    const options = {method: 'POST', headers: {'X-CSRFToken': 'csrf'}, body: '{"file_key":"already-uploaded"}'};
    assert.equal((await ui.send(options)).status, 200);
    assert.equal(ui.calls.length, 2);
    assert.equal(ui.calls[1].options.body, options.body);
    assert.equal(ui.calls[1].options.headers['X-Publication-Confirmation-Token'], 'bound-token');
    assert.equal(ui.calls[1].options.headers['X-CSRFToken'], 'csrf');
});

test('dismissed direct-upload confirmation never retries the model write', async () => {
    const ui = setup(false);
    await assert.rejects(ui.send({}), error => error.reviewSaveCancelled === true);
    assert.equal(ui.calls.length, 1);
});
