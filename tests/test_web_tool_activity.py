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
  await send({type:'text', text:'Complete.'});
  await send({type:'result', duration_ms:5000, interrupted:false, waiting:false, is_error:false});
  check(!visible(row('x')) && !visible(row('r')) && visible(mine.turn.$('.interim')), 'fold');
  mine.turn.$('.turn-foot .steps-toggle').click();
  mine.turn.$('.trail summary').click();
  check(visible(row('x')) && visible(row('r')), 'reopen');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


@pytest.mark.skipif(not shutil.which('chromium'), reason='needs Chromium')
@pytest.mark.parametrize('width', [390, 1280])
def test_tools_visible_until_answer(tmp_path, width):
    site = tmp_path / 'site'
    shutil.copytree(STATIC, site)
    html = site / 'index.html'
    html.write_text(html.read_text().replace('src="/', 'src="./').replace('href="/', 'href="./'))
    script = site / 'app.js'
    source, boot = script.read_text().rsplit('\nfitInput();\nloadMeta();', 1)
    assert 'boot();' in boot
    script.write_text(source + '\n' + PROBE)
    # Root cannot launch sandboxed Chromium. Only the local, synthetic page above is loaded.
    flags = ['--no-sandbox'] if os.geteuid() == 0 else []
    run = subprocess.run(['chromium', *flags, '--headless', '--disable-background-networking', '--disable-gpu',
                          '--no-first-run', f'--user-data-dir={tmp_path / "profile"}', f'--window-size={width},860',
                          '--virtual-time-budget=2000', '--dump-dom', html.as_uri()],
                         check=True, text=True, capture_output=True, timeout=30)
    assert run.stdout.partition('<title>')[2].partition('</title>')[0] == 'PASS'
