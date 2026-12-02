const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {JSDOM} = require('jsdom');

const dom = new JSDOM(`<!doctype html><div id="agent-chat-page" data-request-error="Request failed">
<details class="agent-settings"><summary>Settings</summary>
<form class="agent-delete-thread" action="/delete" data-confirm="Delete?"><input name="csrfmiddlewaretoken" value="test"><button type="submit">Delete</button></form>
</details><input id="agent-thread-search"><span id="agent-no-matches"></span><p id="agent-chat-error" hidden></p></div>`, {url:'http://localhost/agent/chat/1/',runScripts:'outside-only',pretendToBeVisual:true});
const {window} = dom;
const requests = [];
let confirmed = false, fail = true;
window.confirm = () => confirmed;
window.fetch = async (url, options = {}) => {
  requests.push({url:String(url),options});
  if (String(url).endsWith('/delete')) return fail
    ? {ok:false,json:async()=>({error:'Deletion failed'})}
    : {ok:true,json:async()=>({deleted:true,url:'/agent/'})};
  return {ok:true,redirected:false,text:async()=>'<div id="agent-chat-page"><input id="agent-thread-search"><span id="agent-no-matches"></span><p>New conversation</p></div>'};
};
window.eval(fs.readFileSync(path.join(__dirname,'../resources/agent.js'),'utf8'));
const wait = () => new Promise(resolve => setTimeout(resolve,30));
const submit = () => window.document.querySelector('.agent-delete-thread').dispatchEvent(new window.Event('submit',{bubbles:true,cancelable:true}));
(async () => {
  try {
    submit(); await wait();
    assert.equal(requests.length,0,'declining confirmation must not send a request');
    confirmed = true;
    submit(); await wait();
    assert.equal(requests.length,1,'delete form must not also trigger settings autosave');
    assert.equal(requests[0].options.method,'POST');
    assert.equal(requests[0].options.body.get('csrfmiddlewaretoken'),'test');
    assert.equal(window.document.querySelector('#agent-chat-error').textContent,'Deletion failed');
    assert.equal(window.document.querySelector('.agent-delete-thread button').disabled,false);
    fail = false;
    submit(); await wait();
    assert.equal(requests.filter(request=>request.url.endsWith('/delete')).length,2);
    assert.equal(window.location.pathname,'/agent/');
    assert.equal(window.document.querySelector('.agent-delete-thread'),null);
    console.log('Thread deletion passed: confirmation, CSRF POST, no autosave collision, failure retry, navigation.');
  } finally { window.dispatchEvent(new window.Event('pagehide')); window.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
