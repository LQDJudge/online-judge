const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {JSDOM} = require('jsdom');
const root = path.resolve(__dirname, '..');
const html = `<!doctype html><div id="agent-chat-page" data-settings-saving="Saving settings" data-settings-saved="Settings saved" data-settings-error="Invalid settings" data-request-error="Request failed">
<a class="agent-thread selected"><span class="agent-thread-title">Thread</span></a>
<details class="agent-settings agent-chat-settings"><summary>Settings</summary><form action="/settings"><input name="title" value="Thread" required><select name="model"><option>Gemini-3-Flash</option><option>glm-5.3</option><option>Claude-Sonnet-4.6</option></select><select name="reasoning"><option value="">Default</option><option value="high">High</option></select><span class="agent-settings-save-status"></span><button type="submit">Save</button></form></details>
<input id="agent-thread-search"><span id="agent-no-matches"></span><div id="agent-transcript"></div><form id="agent-chat-form" action="/send" data-thread="1"><textarea id="agent-message"></textarea><button id="agent-send"></button></form><button id="agent-stop"></button><span id="agent-working"></span><span id="agent-connection"></span><button id="agent-jump"></button><p id="agent-chat-error"></p></div>`;
const dom = new JSDOM(html, {url:'http://localhost:8000/agent/chat/1/',runScripts:'outside-only',pretendToBeVisual:true});
const {window} = dom;
const calls = [];
let savedModel = 'Gemini-3-Flash', holdNext, fail = false;
window.fetch = async (url, options={}) => {
 const data = options.body ? Object.fromEntries(options.body.entries()) : {};
 calls.push({url:String(url),data});
 if (String(url).endsWith('/settings')) {
  if (holdNext) {const hold=holdNext;holdNext=null;await hold;}
  if (fail) return {ok:false,json:async()=>({fields:{model:[{message:'Model rejected'}]}})};
  savedModel=data.model;
  return {ok:true,json:async()=>({saved:true,title:data.title,model:data.model})};
 }
 if (String(url).endsWith('/send')) {
  calls.at(-1).model=savedModel;
  return {ok:false,json:async()=>({error:'Mock run stopped'})};
 }
 return {ok:true,json:async()=>({enabled:false})};
};
window.eval(fs.readFileSync(path.join(root,'resources/agent-stream.js'),'utf8'));
window.eval(fs.readFileSync(path.join(root,'resources/agent.js'),'utf8'));
const wait = ms => new Promise(resolve=>setTimeout(resolve,ms));
const change = (element,value) => {element.value=value;element.dispatchEvent(new window.Event('change',{bubbles:true}));};
const model = window.document.querySelector('[name=model]');
const title = window.document.querySelector('[name=title]');
const message = window.document.querySelector('#agent-message');
const send = () => window.document.querySelector('#agent-chat-form').dispatchEvent(new window.Event('submit',{bubbles:true,cancelable:true}));
(async()=>{
 try {
  change(model,'glm-5.3');
  await wait(500);
  assert.equal(savedModel,'glm-5.3','Dropdown change must autosave without a button');
  assert.equal(window.document.querySelector('.agent-settings-save-status').textContent,'Settings saved');
  assert(model.value==='glm-5.3','Saving must preserve the form and transcript');
  let release;holdNext=new Promise(resolve=>release=resolve);
  change(model,'Claude-Sonnet-4.6');await wait(450);
  change(model,'glm-5.3');message.value='Use the new model';send();
  await wait(30);
  assert.equal(calls.filter(call=>call.url.endsWith('/send')).length,0,'Message must wait for in-flight settings');
  release();await wait(80);
  assert.equal(calls.filter(call=>call.url.endsWith('/send')).at(-1).model,'glm-5.3','Latest edit must save in order before message dispatch');
  const sent=calls.filter(call=>call.url.endsWith('/send')).length;
  fail=true;change(model,'Claude-Sonnet-4.6');send();await wait(60);
  assert.equal(calls.filter(call=>call.url.endsWith('/send')).length,sent,'Failed settings must block sending with an old model');
  assert(window.document.querySelector('.agent-settings-save-status').classList.contains('red'));
  assert(window.document.querySelector('.agent-settings-save-status').textContent.includes('Model rejected'));
  fail=false;title.value='';title.dispatchEvent(new window.Event('input',{bubbles:true}));await wait(450);
  assert(window.document.querySelector('.agent-settings-save-status').classList.contains('red'));
  title.value='Fixed title';title.dispatchEvent(new window.Event('input',{bubbles:true}));await wait(450);
  assert.equal(savedModel,'Claude-Sonnet-4.6','Fixing invalid input must allow a retry');
  assert.equal(window.document.querySelector('.agent-thread-title').textContent,'Fixed title');
  console.log('Settings autosave passed: dropdown persistence, serialized rapid edits, send waits, failed save blocks send, invalid form recovery, title updates.');
 } finally {window.dispatchEvent(new window.Event('pagehide'));window.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
