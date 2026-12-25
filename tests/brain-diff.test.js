// Run with node --test tests/brain-diff.test.js. No browser or dependencies needed.
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = path.join(__dirname, '../pris/channels/web/static/assets/brain-diff.js');
const groups = vm.runInNewContext(fs.readFileSync(source, 'utf8') + '\nbrainGroups');

test('one row per skill or folder, with only its patch', () => {
  const files = ['MEMORY.md', 'skills/actions/shop/SKILL.md', 'skills/actions/shop/folder/a b',
    'skills/actions/shop/removed', 'skills/knowledge/audio/SKILL.md', 'users/profile.md'];
  const meta = ['index a..b', 'index c..d', 'new file mode 100644', 'deleted file mode 100644',
    'similarity index 100%\nrename from skills/knowledge/test/SKILL.md\nrename to skills/knowledge/audio/SKILL.md', 'old mode 100644\nnew mode 100755'];
  const chunks = files.map((name, i) => `diff --git a/${name} b/${name}\n${meta[i]}\n`);
  const rows = groups({files, diff:chunks.join('')});
  assert.deepEqual(Array.from(rows, r => r.name), ['Brain', 'shop', 'audio', 'users/']);
  assert.equal(rows[1].counts, '1 added · 1 modified · 1 removed');
  assert.equal(rows[1].diff, chunks.slice(1,4).join(''));
  assert.equal(rows[2].counts, '1 modified');
  assert.equal(rows.map(r => r.diff).join(''), chunks.join(''));
});

test('keep a legacy diff intact if its sections cannot be matched', () => {
  const diff = '--- a/file\n+++ b/file\n+hello\n';
  const rows = groups({files:['file', 'other'], diff});
  assert.equal(rows.length, 1);
  assert.equal(rows[0].counts, '2 files');
  assert.equal(rows[0].diff, diff);
});
