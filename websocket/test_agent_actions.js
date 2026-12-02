const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {JSDOM} = require('jsdom');
const root = path.resolve(__dirname, '..');
const fixture = `<!doctype html><div id="agent-chat-page" data-grant-url="/grant" data-activity="Tool activity" data-agent="Agent" data-interrupted-action="Interrupted" data-title="Old name">
<a class="agent-thread selected" data-title="Old name" href="/agent/chat/1/"><span class="agent-thread-title">Old name</span></a><details class="agent-chat-settings"><summary>Settings</summary><input name="title" value="Old name"></details>
<input id="agent-thread-search"><span id="agent-no-matches"></span>
<div id="agent-transcript"><div class="agent-turn" data-run-id="run" data-status="running" data-url="/events" data-cursor="0"><div class="agent-run-events"></div><div class="agent-run-footer"><span class="agent-run-status"></span><span class="agent-run-usage"></span></div><p class="agent-run-error"></p></div></div>
<form id="agent-chat-form" data-thread="1"><textarea id="agent-message"></textarea><button id="agent-send"></button></form><button id="agent-stop"></button><span id="agent-working"></span><span id="agent-connection"></span><button id="agent-jump"></button><p id="agent-chat-error"></p></div>`;
const dom = new JSDOM(fixture, {url:'http://localhost:8000/agent/chat/1/', runScripts:'outside-only', pretendToBeVisual:true});
const {window} = dom;
const callbacks = {};
window.fetch = async url => ({ok:true,status:200,json:async()=>String(url)==='/grant'?{enabled:true,url:'/socket',channel:'channel',grant:'test'}:{status:'running',events:[],usage_complete:true}});
window.io = () => ({on(name, fn){callbacks[name]=fn;return this;},emit(name,data,fn){if(fn)fn(null,{status:'success'});return this;},timeout(){return this;},connect(){callbacks.connect();},disconnect(){}});
window.eval(fs.readFileSync(path.join(root,'resources/agent-stream.js'),'utf8'));
window.eval(fs.readFileSync(path.join(root,'resources/agent.js'),'utf8'));
const deliver = data => callbacks.message({channel:'channel',message:{run_id:'run',...data}});
const send = (id,key,state,phase,content='{}',extra={}) => deliver({type:'agent_event',event:{id,kind:state==='running'?'tool_start':'execution',content,activity:{key,state,phase,label:'Submit solution',state_label:state,icon:'paper-plane',context:'graph123',...extra}}});
(async()=>{
 try {
  await new Promise(resolve=>setTimeout(resolve,30));
  await deliver({type:'agent_thread_title',title:'Graph problem'});
  assert.strictEqual(window.document.querySelector('.agent-thread-title').textContent,'Graph problem');
  const titleField=window.document.querySelector('.agent-chat-settings [name=title]');
  assert.strictEqual(titleField.value,'Graph problem');
  titleField.value='Unsaved human edit';
  await deliver({type:'agent_thread_title',title:'Updated graph title'});
  assert.strictEqual(titleField.value,'Unsaved human edit','Live title must preserve an unsaved manual edit without a header');
  await send(1,'submit','running',0);
  let action=window.document.querySelector('.agent-action');
  assert.strictEqual(action.dataset.state,'running');
  assert.strictEqual(action.open,false);
  await send(2,'submit','completed',1,'{}',{summary:'Queued for judging',links:[{label:'Submission #42',url:'/submission/42'},{label:'Unsafe',url:'javascript:alert(1)'}]});
  assert.strictEqual(action.querySelector('.agent-action-summary').textContent,'Queued for judging');
  assert.strictEqual(action.querySelectorAll('.agent-action-links a').length,1);
  assert.strictEqual(action.querySelector('.agent-action-links a').getAttribute('href'),'/submission/42');
  action.open=true;
  await send(3,'submit','failed',2,'{"error":"<img src=x onerror=alert(1)>"}');
  await send(4,'submit','running',0);
  await send(2,'submit','completed',1);
  assert.strictEqual(window.document.querySelectorAll('.agent-action').length,1,'One bubble per call across retries and reordered delivery');
  assert.strictEqual(action.dataset.state,'failed','Late start and gateway result cannot regress the final failure');
  assert.strictEqual(action.open,true,'Updates preserve expanded details');
  assert.strictEqual(action.querySelectorAll('[data-event-id]').length,4,'Duplicate delivery does not duplicate details');
  assert.strictEqual(action.querySelector('img'),null,'Tool output stays inert text');
  assert(action.textContent.includes('<img src=x onerror=alert(1)>'));
  await send(5,'compile','running',0);
  assert.strictEqual(window.document.querySelectorAll('.agent-action-group').length,1,'Consecutive calls share a group');
  await deliver({type:'agent_event',event:{id:7,kind:'assistant',message_key:'reply',content:'Compilation finished.'}});
  await send(8,'review','running',0,'{}',{name:'review_problem'});
  assert.strictEqual(window.document.querySelectorAll('.agent-action-group').length,2,'A reply separates consecutive action groups');
  assert.deepStrictEqual(Array.from(window.document.querySelector('.agent-run-events').children).map(node=>node.classList.contains('agent-action-group')?'group':'reply'),['group','reply','group']);
  await send(9,'submit','failed',2);
  assert.strictEqual(action.closest('.agent-action-group'),window.document.querySelector('.agent-action-group'),'Updates keep the original position');
  assert.strictEqual(window.document.querySelector('[data-action-key=review]').dataset.tool,'review_problem');
  await send(10,'image','completed',1,'{}',{name:'upload_image',label:'Upload image',summary:'827 × 632 px',links:[{label:'diagram.png',url:'https://cdn.example.test/pagedown-uploads/random/diagram.png'},{label:'Unsafe',url:'javascript:alert(1)'}]});
  const image = window.document.querySelector('[data-action-key=image]');
  assert.strictEqual(image.querySelectorAll('.agent-action-links a').length,1);
  assert.strictEqual(image.querySelector('a').href,'https://cdn.example.test/pagedown-uploads/random/diagram.png');
  assert.strictEqual(image.querySelector('a').target,'_blank');
  await deliver({type:'agent_status',status:'cancelled',status_label:'Cancelled',input_tokens:0,output_tokens:0,usage_complete:true});
  assert.strictEqual(window.document.querySelector('[data-action-key=compile]').dataset.state,'interrupted');
  await send(6,'late-start','running',0);
  assert.strictEqual(window.document.querySelector('[data-action-key=late-start]').dataset.state,'interrupted');
  assert.strictEqual(window.document.querySelector('#agent-working').hidden,true,'Terminal status hides working indicator');
  assert.strictEqual(window.document.querySelector('#agent-stop').hidden,true,'Terminal status hides stop button');
  await deliver({type:'agent_stream',stream:{message_key:'partial',revision:1,content:'Partial reply',content_html:'<p>Partial reply</p>'}});
  assert.strictEqual(window.document.querySelector('[data-message-key=partial]').classList.contains('agent-message-streaming'),false,'Late partial text cannot animate a finished run');
  console.log('Agent action tests passed: live state, one bubble per call, reordered/duplicate events, expanded details preserved, inert output and cancellation.');
 } finally {window.dispatchEvent(new window.Event('pagehide'));window.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
