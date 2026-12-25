// A brain event describes the turn's before/after snapshots, not the current inbox.
function brainGroups({ files, diff }) {
  const groups = new Map();
  const patches = diff.split(/(?=^diff --git )/m);
  // Git lists the same destinations in --name-only and the patch, including renames.
  // Keep unusual or older formats intact rather than attaching a patch to the wrong file.
  if (patches.length !== files.length || !patches.every(p => p.startsWith('diff --git '))) {
    return [{ name: 'Brain', files, diff, counts: `${files.length} files` }];
  }
  files.forEach((file, i) => {
    const parts = file.split('/');
    const skill = parts[0] === 'skills' && parts.length >= 3;
    const name = skill ? parts[parts.length >= 4 && ['actions', 'knowledge'].includes(parts[1]) ? 2 : 1]
      : parts.length > 1 ? parts[0] + '/' : 'Brain';
    if (!groups.has(name)) groups.set(name, { name, files: [], patches: [], added: 0, modified: 0, removed: 0 });
    const group = groups.get(name);
    const patch = patches[i];
    group.files.push(file);
    group.patches.push(patch);
    if (/^new file mode /m.test(patch)) group.added++;
    else if (/^deleted file mode /m.test(patch)) group.removed++;
    else group.modified++;
  });
  return [...groups.values()].map(group => ({
    name: group.name, files: group.files, diff: group.patches.join(''),
    counts: ['added', 'modified', 'removed'].filter(k => group[k]).map(k => `${group[k]} ${k}`).join(' · '),
  }));
}

// Both chat and admin history load large diffs. Build the line nodes only on first open.
function brainDiff(event) {
  const fragment = document.createDocumentFragment();
  for (const group of brainGroups(event)) {
    const details = document.createElement('details');
    details.className = 'brain-diff';
    const summary = document.createElement('summary');
    const name = document.createElement('span');
    name.className = 'brain-group';
    name.textContent = group.name;
    const counts = document.createElement('span');
    counts.className = 'brain-counts';
    counts.textContent = group.counts;
    summary.append(name, counts);
    details.append(summary);
    details.ontoggle = () => {
      if (!details.open) return;
      details.ontoggle = null;
      const files = document.createElement('ul');
      for (const path of group.files) {
        const item = document.createElement('li');
        item.textContent = path;
        files.append(item);
      }
      const pre = document.createElement('pre');
      pre.className = 'diff';
      for (const line of group.diff.replace(/\n$/, '').split('\n')) {
        const span = document.createElement('span');
        if (/^(diff --git|index |--- |\+\+\+ )/.test(line)) span.className = 'diff-meta';
        else if (line.startsWith('@@')) span.className = 'diff-hunk';
        else if (line.startsWith('+')) span.className = 'diff-add';
        else if (line.startsWith('-')) span.className = 'diff-del';
        span.textContent = line;
        pre.append(span);
      }
      details.append(files, pre);
    };
    fragment.append(details);
  }
  return fragment;
}
