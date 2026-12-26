"""A conversation's row stays where it is while its star is clicked through the markers, in a local browser."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[1] / "pris/channels/web/static"

# The page's own list code, against a server that lists "old" only while it is a favorite, as the real one does.
PROBE = r'''
(async () => {
  me = {admin: false, linked: true};
  loadModelLine = () => {};
  const row = (id, at) => ({id, title: id, source: 'web', state: 'idle', unread: null, question: null, agents: [],
    activity: null, waiting_since: null, last_activity_at: at, snippet: null});
  const rows = [row('a', 9e8), row('b', 8e8), row('c', 7e8), row('old', 1e6)];
  const saved = {old: 'heart'};
  const prefs = {source: '', favorites: false, unread: false, collapsed: []};
  readList = async url => structuredClone(url.startsWith('/api/favorites') ? saved : url.startsWith('/api/list-prefs') ? prefs
    : rows.filter(c => c.id !== 'old' || 'old' in saved));
  call = async (url, {method}) => {
    const id = url.split('/')[3];
    if (method === 'DELETE') delete saved[id]; else saved[id] = new URL(url, 'http://x').searchParams.get('marker');
    return {ok: true};
  };
  const wait = ms => new Promise(done => setTimeout(done, ms));
  const place = id => {
    const items = [...historyList.children];
    const at = items.findIndex(li => li.dataset.key === id);
    if (at < 0) return 'gone';
    return items.slice(0, at).findLast(li => li.dataset.key.startsWith('group:')).dataset.key.slice(6);
  };
  const click = async id => { historyList.querySelector(`.star[data-id="${id}"]`).click(); await wait(100); };
  const expect = (id, marker, section, step) => {
    const now = `${saved[id] ?? 'off'} in ${place(id)}`;
    if (now !== `${marker} in ${section}`) throw Error(`${step}: ${now}`);
  };
  await loadHistory();
  expect('old', 'heart', 'favorites', 'start');
  // From a favorite: off, then through the markers, never leaving the section.
  for (const marker of ['off', 'star', 'heart', 'fire', 'pin', 'bulb', 'star']) {
    await click('old');
    expect('old', marker, 'favorites', 'cycle');
  }
  await wait(2300);
  expect('old', 'star', 'favorites', 'settled');
  // One click takes it off: it stays, also over a refresh, and leaves when the clicking is over.
  await click('old');
  await loadHistory();
  expect('old', 'off', 'favorites', 'held over a refresh');
  await wait(1500);
  expect('old', 'off', 'favorites', 'still held');
  await wait(900);
  expect('old', 'off', 'gone', 'let go');
  // Into the favorites: it waits in Recent, and a click on another row makes both wait.
  await click('b');
  expect('b', 'star', 'recent', 'added');
  await wait(1500);
  await click('c');
  await wait(1000);
  expect('b', 'star', 'recent', 'waits for the other row');
  await wait(1300);
  expect('b', 'star', 'favorites', 'moved');
  expect('c', 'star', 'favorites', 'moved too');
  // With the filter on, one taken off stays clickable.
  prefs.favorites = true;
  await loadHistory();
  await click('b');
  expect('b', 'off', 'favorites', 'filtered');
  await click('b');
  expect('b', 'star', 'favorites', 'filtered, back on');
  document.title = 'PASS';
})().catch(err => { document.title = 'FAIL ' + err.message; });
'''


@pytest.mark.skipif(not shutil.which("chromium"), reason="needs Chromium")
def test_a_row_keeps_its_place_while_its_marker_is_cycled(tmp_path):
    site = tmp_path / "site"
    shutil.copytree(STATIC, site)
    html = site / "index.html"
    html.write_text(html.read_text().replace('src="/', 'src="./').replace('href="/', 'href="./'))
    script = site / "app.js"
    source, boot = script.read_text().rsplit("\nfitInput();\nloadMeta();", 1)
    assert "boot();" in boot
    script.write_text(source + "\n" + PROBE)
    # Root cannot launch sandboxed Chromium. Only the local, synthetic page above is loaded.
    flags = ["--no-sandbox"] if os.geteuid() == 0 else []
    run = subprocess.run(["chromium", *flags, "--headless", "--disable-background-networking", "--disable-gpu",
                          "--no-first-run", f"--user-data-dir={tmp_path / 'profile'}", "--window-size=1280,860",
                          "--virtual-time-budget=30000", "--dump-dom", html.as_uri()],
                         check=True, text=True, capture_output=True, timeout=60)
    assert run.stdout.partition("<title>")[2].partition("</title>")[0] == "PASS"
