"""Exercise the chat's live tool list in a local browser with synthetic stream events only."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest


STATIC = Path(__file__).parents[1] / 'pris/channels/web/static'

# Use the actual turn, template, CSS and SSE handler, with no server or account.
PROBE = r'''
(async () => {
  me = {admin: false};
  loadHistory = loadModelLine = () => {};
  body.classList.remove('empty');
  setBusy(true);
  const check = (ok, reason) => { if (!ok) throw Error(reason); };
  const visible = node => node && node.getBoundingClientRect().height > 0 && node.checkVisibility();
  const events = [{type:'user', text:'Check this', images:[], files:[], at:Date.now()/1000, seq:1}];
  const mine = {turn:drawThread(events,true).last};
  async function send(event) {
    event.seq = events.length + 1;
    events.push(event);
    await follow(new Response(`data: ${JSON.stringify(event)}\n\n`), mine);
  }
  await send({type:'tool_use', id:'b', name:'Bash', input:{description:'Check status',command:'true'}});
  const row = id => mine.turn.steps.get(id).querySelector('summary');
  check(visible(row('b')) && row('b').innerText.includes('Bash') && row('b').innerText.includes('Check status'), 'first call');
  check(row('b').getBoundingClientRect().bottom <= dock.getBoundingClientRect().top, 'under composer');
  const copies = () => mine.turn.el.innerText.split('Check status').length - 1;
  check(copies() === 1 && visible(row('b').querySelector('.activity-elapsed')), 'one shell with timer');
  const task = {type:'task', task_id:'job', phase:'started', tool_use_id:'b', task_type:'local_bash',
                description:'Check status', last_tool:null, status:'running', summary:null};
  await send(task);
  await send({...task, phase:'progress', tool_use_id:null});
  check(copies() === 1, 'linked task is part of the call');
  await send({type:'tool_use', id:'same', name:'Bash', input:{description:'Check status',command:'true'}});
  check(copies() === 2, 'distinct calls with the same label');
  await send({type:'tool_result', tool_use_id:'same', content:'OK', is_error:false});
  await send({type:'tool_use', id:'r', name:'Read', input:{file_path:'README.md'}});
  await send({type:'tool_result', tool_use_id:'b', content:'OK', is_error:false});
  check(row('b').innerText.includes('Running') && copies() === 2, 'task outlives tool result');
  await send({...task, phase:'done', status:'completed', tool_use_id:null, summary:'Complete'});
  check(!row('b').querySelector('.activity-elapsed') && copies() === 2, 'timer stops');
  check(row('b').innerText.includes('Done') && row('r').innerText.includes('Running'), 'parallel calls');
  mine.turn.drop();
  mine.turn = drawThread(events,true).last;
  check(visible(row('b')) && visible(row('r')) && copies() === 2, 'reconnect');
  await send({type:'tool_result', tool_use_id:'r', content:'missing', is_error:true});
  await send({type:'text', text:'Checking one more thing.'});
  await send({type:'tool_use', id:'x', name:'mcp__demo__list_items', input:{}});
  check(visible(row('r')) && row('r').innerText.includes('Failed') && visible(row('x')), 'history after update');
  await send({type:'tool_result', tool_use_id:'x', content:'[]', is_error:false});
  await send({type:'thinking', agent:null, text:'Weighing it. Then the rest.'});
  await send({type:'tool_use', id:'q', name:'mcp__pris__ask_user', input:{}});
  await send({type:'question', id:'ask', question:'Which one?', options:null});
  const thought = () => mine.turn.$('.thought');
  const card = () => mine.turn.$('.question-card');
  await send({type:'question_answered', id:'ask', answer:'This one', status:'answered'});
  await send({type:'tool_result', tool_use_id:'q', content:'This one', is_error:false});
  check(visible(thought()) && visible(card()) && visible(mine.turn.$('.interim')), 'all stands while it runs');
  await send({type:'text', text:'Complete.'});
  await send({type:'result', duration_ms:5000, interrupted:false, waiting:false, is_error:false});
  const held = () => [row('x'), row('r'), thought(), card(), mine.turn.$('.interim')];
  check(mine.turn.el.querySelectorAll('.trail').length === 1 && !held().some(visible), 'one line');
  mine.turn.$('.trail summary').click();
  check(held().every(visible), 'reopen');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


CONTROLS = r'''
(async () => {
  me = {admin: false};
  loadHistory = loadModelLine = () => {};
  body.classList.remove('empty');
  setBusy(true);
  current = 'conv';
  const check = (ok, reason) => { if (!ok) throw Error(reason); };
  const asked = [];
  call = async (url, options) => { asked.push(`${options.method} ${url}`); return new Response(null, {status:204}); };
  const events = [{type:'user', text:'Build it', images:[], files:[], at:Date.now()/1000, seq:1}];
  const mine = {turn:drawThread(events,true).last};
  async function send(event) {
    event.seq = events.length + 1;
    events.push(event);
    await follow(new Response(`data: ${JSON.stringify(event)}\n\n`), mine);
  }
  const step = () => mine.turn.steps.get('b');
  const buttons = () => [...step().querySelectorAll('summary .task-controls button')];
  const names = () => buttons().map(b => b.textContent).join();
  await send({type:'tool_use', id:'b', name:'Bash', input:{description:'Build',command:'make'}});
  check(names() === '', 'not a task yet');
  const task = {type:'task', task_id:'job', phase:'started', tool_use_id:'b', task_type:'local_bash',
                description:'Build', last_tool:null, status:'running', summary:null};
  await send(task);
  check(names() === 'Background,Stop', `waiting: ${names()}`);
  const box = buttons()[1].getBoundingClientRect();
  check(box.width > 0 && box.right <= innerWidth, 'in view');
  buttons()[0].click();
  check(!step().open, 'the row stays closed');
  await send({type:'tool_result', tool_use_id:'b', content:'In the background', is_error:false});
  check(names() === 'Stop', `background: ${names()}`);
  buttons()[0].click();
  check(asked.join() === 'POST /api/conversations/conv/tasks/job/background,POST /api/conversations/conv/tasks/job/stop', asked.join());
  await send({...task, phase:'done', status:'stopped', summary:'Build'});
  check(names() === '', 'ended');
  await send({...task, task_id:'flow', tool_use_id:'w', task_type:'local_workflow', workflow_name:'audit'});
  const flow = mine.turn.$('.activities .task-controls');
  check(flow.textContent === 'Stop', 'workflow');
  await send({type:'text', text:'Started it.'});
  await send({type:'result', duration_ms:5000, interrupted:false, waiting:true, is_error:false});
  check(mine.turn.done && !mine.turn.el.innerText.includes('incomplete'), 'ends with its answer');
  check(!mine.turn.el.querySelector('.task-controls'), 'nothing left to stop');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


THREAD = r'''
(async () => {
  me = {admin: false};
  loadHistory = loadModelLine = restoreDraft = () => {};
  setConversation = id => { current = id; };
  transition = change => change();
  const check = (expected, reason) => {
    const actual = [...thread.children].map(t => Number(t.open)).join('');
    if (actual !== expected) throw Error(`${reason}: ${actual}`);
  };
  let seq = 0;
  const turn = text => [
    {type:'user', text, images:[], files:[], at:Date.now()/1000, seq:++seq},
    {type:'text', text:'Reply', seq:++seq},
    {type:'result', duration_ms:500, interrupted:false, waiting:false, is_error:false, seq:++seq},
  ];
  const historyEvents = [...turn('first'), ...turn('second'), ...turn('third')];
  call = async () => Response.json({events:historyEvents, queued:[], running:false, starting:false, fork:false, fork_of:null, forks:[]});
  await openConversation('sample');
  check('111', 'history');
  thread.children[1].open = false;
  const reply = events => new Response(events.map(ev => `data: ${JSON.stringify(ev)}\n\n`).join(''));
  callAfterEffort = async () => reply(turn('fourth'));
  await ask('fourth', [], []);
  check('1011', 'send');
  sentHere.add('queued');
  await follow(reply(turn('queued')), {turn:thread.lastElementChild.turn});
  check('10111', 'queue');
  callAfterEffort = async () => reply(turn('edited'));
  await editTurn(thread.lastElementChild.turn, 'edited');
  check('10111', 'edit');
  await follow(reply(turn('remote')), {turn:thread.lastElementChild.turn});
  check('101111', 'remote');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


BTW_WINDOW = r'''
(async () => {
  me = {admin: false};
  loadHistory = loadModelLine = reportView = () => {};
  history.pushState = () => {};
  body.classList.remove('empty');
  current = 'conv';
  const check = (ok, reason) => { if (!ok) throw Error(reason); };
  const requests = [];
  let opened = null;
  openConversation = async id => { opened = id; setConversation(id); };
  callAfterEffort = async (url, options) => {
    const payload = JSON.parse(options.body);
    requests.push({url, payload});
    if (url.endsWith('/btw')) {
      const frames = [
        {type:'delta', text:`Answer to ${payload.question}`},
        {type:'done', text:`Answer to ${payload.question}`},
      ];
      return new Response(frames.map(f => `data: ${JSON.stringify(f)}\n\n`).join(''));
    }
    if (url.endsWith('/btw/fork')) return Response.json({id: 'forked-1'});
    throw Error(`unexpected url: ${url}`);
  };
  sideQuestion('first question');
  await new Promise(r => setTimeout(r, 30));
  check(btwDialog.open && btwLog.innerText.includes('Answer to first question'), 'first answered');
  btwMinimize.click();
  check(!btwDialog.open && !btwTray.hidden && btwTray.querySelectorAll('.btw-chip').length === 1, 'minimized first');
  sideQuestion('second question');
  await new Promise(r => setTimeout(r, 30));
  btwMinimize.click();
  check(btwTray.querySelectorAll('.btw-chip').length === 2, 'stacked two chips');
  setConversation('other');
  check(btwTray.hidden, 'hidden on other conversation');
  setConversation('conv');
  check(!btwTray.hidden && btwTray.querySelectorAll('.btw-chip').length === 2, 'restored tray on return');
  btwTray.querySelector('.btw-chip-open').click();
  check(btwDialog.open && btwLog.innerText.includes('first question') && btwTray.querySelectorAll('.btw-chip').length === 1, 'restored first');
  check(btwFork.disabled && btwAsk.disabled, 'buttons disabled while empty');
  btwInput.value = 'continue from here';
  btwInput.dispatchEvent(new Event('input'));
  check(!btwFork.disabled && !btwAsk.disabled, 'buttons enabled with text');
  btwFork.click();
  await new Promise(r => setTimeout(r, 30));
  check(!btwDialog.open && opened === 'forked-1', 'forked and opened');
  const forkReq = requests.find(r => r.url === '/api/conversations/conv/btw/fork');
  check(forkReq && forkReq.payload.reply === 'continue from here' && forkReq.payload.earlier.length === 1, 'fork payload');
  setConversation('conv');
  check(btwTray.querySelectorAll('.btw-chip').length === 1, 'second chip remains');
  btwTray.querySelector('.btw-chip-close').click();
  check(btwTray.hidden && btwTray.querySelectorAll('.btw-chip').length === 0, 'dismissed remaining chip');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


@pytest.mark.skipif(not shutil.which('chromium'), reason='needs Chromium')
@pytest.mark.parametrize('width', [390, 1280])
@pytest.mark.parametrize('probe', [PROBE, THREAD, CONTROLS, BTW_WINDOW], ids=['tool-trail', 'turn-folds', 'task-controls', 'btw-window'])
def test_chat_visibility(tmp_path, width, probe):
    site = tmp_path / 'site'
    shutil.copytree(STATIC, site)
    html = site / 'index.html'
    html.write_text(html.read_text().replace('src="/', 'src="./').replace('href="/', 'href="./'))
    script = site / 'app.js'
    source, boot = script.read_text().rsplit('\nfitInput();\nloadMeta();', 1)
    assert 'boot();' in boot
    script.write_text(source + '\n' + probe)
    # Root cannot launch sandboxed Chromium. Only the local, synthetic page above is loaded.
    flags = ['--no-sandbox'] if os.geteuid() == 0 else []
    run = subprocess.run(['chromium', *flags, '--headless', '--disable-background-networking', '--disable-gpu',
                          '--no-first-run', f'--user-data-dir={tmp_path / "profile"}', f'--window-size={width},860',
                          '--virtual-time-budget=2000', '--dump-dom', html.as_uri()],
                         check=True, text=True, capture_output=True, timeout=30)
    assert run.stdout.partition('<title>')[2].partition('</title>')[0] == 'PASS'
