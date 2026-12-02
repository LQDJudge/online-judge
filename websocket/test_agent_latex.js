// Run with npm test; jsdom and the site KaTeX version are locked dev dependencies.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {JSDOM} = require('jsdom');

const root = path.resolve(__dirname, '..');
const channel = 'test-agent-channel';
const math = tex => `<span class="arithmatex">\\(${tex}\\)</span>`;
function page(formula = 'x^2') {
  return `<!doctype html><div id="agent-chat-page" data-grant-url="/grant" data-agent="Agent" data-streaming="Streaming" data-interrupted="Interrupted" data-live="Live" data-fallback="Fallback" data-working="Working" data-request-error="Request failed">
    <input id="agent-thread-search"><span id="agent-no-matches" hidden></span>
    <a class="agent-thread" data-title="Other" href="/agent/chat/2/">Other</a>
    <div id="agent-transcript"><div class="agent-turn" data-run-id="run-1" data-url="/events" data-status="running" data-cursor="1">
      <div class="agent-run-events"><article class="agent-message agent-message-assistant" data-event-id="1" data-message-key="history"><div class="agent-message-label">Agent</div><div class="agent-message-body">${math(formula)}</div></article></div>
      <div class="agent-run-footer"><span class="agent-run-status"></span><span class="agent-run-usage"></span></div><p class="agent-run-error" hidden></p>
    </div></div>
    <form id="agent-chat-form" action="/send" data-thread="1"><input name="csrfmiddlewaretoken" value="test"><textarea id="agent-message"></textarea><button id="agent-send">Send</button></form>
    <button id="agent-stop" hidden>Stop</button><span id="agent-working"></span><span id="agent-connection"></span><button id="agent-jump" hidden></button><p id="agent-chat-error" hidden></p>
  </div>`;
}
const dom = new JSDOM(page(), {url: 'http://localhost:8000/agent/chat/1/', runScripts: 'outside-only', pretendToBeVisual: true});
const {window} = dom;
window.eval(fs.readFileSync(require.resolve('katex'), 'utf8'));
let callbacks = {};
let state = {id: 'run-1', run_id: 'run-1', status: 'running', status_label: 'Running', events: [], stream: null, input_tokens: 0, output_tokens: 0, usage_complete: true};
window.fetch = async url => {
  if (String(url) === '/grant') return {ok: true, status: 200, json: async () => ({enabled: true, url: 'http://localhost:15100', grant: 'test', channel})};
  if (String(url) === '/events') return {ok: true, status: 200, json: async () => state};
  return {ok: true, status: 200, redirected: false, url: String(url), text: async () => page('y^3')};
};
window.io = () => {
  callbacks = {};
  return {
    connected: true,
    on(name, callback) {callbacks[name] = callback; return this;},
    emit(name, data, callback) {if (callback) callback(null, {status: 'success'}); return this;},
    timeout() {return this;},
    connect() {callbacks.connect();},
    disconnect() {this.connected = false;}
  };
};
window.eval(fs.readFileSync(path.join(root, 'resources/katex_config.js'), 'utf8'));
window.eval(fs.readFileSync(path.join(root, 'resources/agent-stream.js'), 'utf8'));
window.eval(fs.readFileSync(path.join(root, 'resources/agent.js'), 'utf8'));
const tick = () => new Promise(resolve => setTimeout(resolve, 20));
const deliver = message => callbacks.message({channel, message: {run_id: 'run-1', ...message}});
const live = () => window.document.querySelector('[data-message-key="live"]');

(async () => {
  try {
    await tick();
    assert(window.document.querySelector('[data-message-key="history"] .katex'), 'Loaded history should render KaTeX');
    assert.strictEqual(window.MathJax, undefined);
    await deliver({type: 'agent_stream', stream: {message_key: 'live', revision: 1, content: 'Partial $x^2', content_html: '<p>Partial $x^2</p>'}});
    assert.strictEqual(live().querySelector('.katex'), null, 'Unfinished math should stay as text');
    const html = `<p>Inline ${math('x^2')}.</p><div class="arithmatex">\\[\\sum_{i=1}^n i\\]</div><pre><code>$z$</code></pre>`;
    await deliver({type: 'agent_stream', stream: {message_key: 'live', revision: 2, content: 'Completed math', content_html: html}});
    assert.strictEqual(live().querySelectorAll('.katex').length, 2, 'Inline and display math should render during streaming');
    assert(live().querySelector('.katex-display'), 'Block math should use display mode');
    assert.strictEqual(live().querySelector('code').textContent, '$z$', 'Code must remain literal');
    await deliver({type: 'agent_stream', stream: {message_key: 'live', revision: 3, content: 'Malformed math', content_html: math('\\notacommand{')}});
    assert(live().querySelector('.katex-error'), 'Malformed math should be visible without breaking streaming');
    const final = {id: 2, kind: 'assistant', message_key: 'live', content: 'Final formula', content_html: math('\\frac{n(n+1)}{2}')};
    await deliver({type: 'agent_event', event: final});
    assert(live().querySelector('.katex'), 'The final message must render math');
    assert(!live().classList.contains('agent-message-streaming'));
    await deliver({type: 'agent_stream', stream: {message_key: 'live', revision: 4, content_html: '<p>Stale text</p>'}});
    assert(live().querySelector('.katex'), 'Late partials must not replace final math');
    window.document.querySelector('.agent-thread').click();
    await tick();
    assert.strictEqual(window.location.pathname, '/agent/chat/2/');
    assert(window.document.querySelector('[data-message-key="history"] .katex'), 'Thread navigation must render saved math without a reload');
    console.log('Agent LaTeX tests passed: streaming, incomplete/invalid math, final replies, code and thread navigation.');
  } finally {
    window.dispatchEvent(new window.Event('pagehide'));
    window.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
