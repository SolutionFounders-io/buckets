/* Buckets dashboard: overview, bucket browser, uploads. No build step. */
(() => {
  'use strict';

  const CSRF = document.querySelector('meta[name="csrf-token"]').content;
  const MAX_UPLOAD = Number(document.querySelector('meta[name="max-upload-mb"]').content) * 1024 * 1024;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  const state = {
    buckets: [],
    bucket: null,      // current bucket name
    path: [],          // current folder pieces inside the bucket
    tree: null,        // file tree of the current bucket
    selected: new Set(),
    sort: { key: 'name', dir: 1 },
    filter: '',
  };

  // ------------------------------------------------------------------ utils
  const esc = value => String(value ?? '')
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#039;');
  const enc = path => path.split('/').filter(Boolean).map(encodeURIComponent).join('/');
  const icon = (name, cls = 'icon') => `<svg class="${cls}"><use href="#i-${name}"/></svg>`;
  const plural = (n, word) => `${n.toLocaleString()} ${word}${n === 1 ? '' : 's'}`;

  function formatSize(bytes) {
    if (bytes == null) return '';
    if (bytes < 1024) return `${bytes} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let value = bytes / 1024, unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
    return `${value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
  }

  function formatDate(seconds) {
    if (!seconds) return '';
    const date = new Date(seconds * 1000);
    const diff = (Date.now() - date) / 1000;
    if (diff < 60) return 'Just now';
    if (diff < 3600) return `${Math.floor(diff / 60)} min ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} h ago`;
    if (diff < 86400 * 7) return `${Math.floor(diff / 86400)} d ago`;
    return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: date.getFullYear() === new Date().getFullYear() ? undefined : 'numeric' });
  }

  // Buckets live on another hostname when the dashboard has its own.
  const bucketsUrl = document.querySelector('meta[name="buckets-url"]').content || location.origin;
  const publicUrl = (bucket, path = '') => `${bucketsUrl}/b/${encodeURIComponent(bucket)}/${enc(path)}`;

  function fileKind(name) {
    const ext = name.split('.').pop().toLowerCase();
    if (['html', 'htm'].includes(ext)) return ['html', 'code'];
    if (['css', 'scss'].includes(ext)) return ['css', 'code'];
    if (['js', 'mjs', 'json', 'ts', 'map', 'xml', 'txt', 'md', 'webmanifest'].includes(ext)) return ['js', 'code'];
    if (['png', 'jpg', 'jpeg', 'gif', 'svg', 'webp', 'avif', 'ico', 'bmp'].includes(ext)) return ['img', 'image'];
    return ['', 'file'];
  }

  // Mirror werkzeug's secure_filename closely enough to predict server names.
  function serverName(name) {
    let out = name.normalize('NFKD').replace(/[^\x00-\x7F]/g, '');
    out = out.replace(/[/\\]/g, ' ').trim().split(/\s+/).join('_');
    out = out.replace(/[^A-Za-z0-9_.-]/g, '').replace(/^[._]+|[._]+$/g, '');
    return out;
  }

  // ------------------------------------------------------------------ API
  async function api(url, options = {}) {
    const headers = { ...(options.headers || {}), 'X-CSRF-Token': CSRF };
    if (options.json !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(options.json);
    }
    const response = await fetch(url, { ...options, headers, credentials: 'same-origin' });
    if (response.status === 401) { location.href = '/login?next=' + encodeURIComponent('/' + location.hash); throw new Error('Signed out'); }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.error || response.statusText || 'Request failed');
    }
    return response.status === 204 ? null : response.json();
  }
  const bucketApi = (bucket, rest = '') => `/api/buckets/${encodeURIComponent(bucket)}${rest}`;

  // ------------------------------------------------------------------ toasts
  function toast(message, type = 'ok') {
    const el = document.createElement('div');
    el.className = `toast ${type === 'error' ? 'error' : ''}`;
    el.innerHTML = `${icon(type === 'error' ? 'x' : 'check')}<span>${esc(message)}</span>`;
    $('#toasts').append(el);
    while ($('#toasts').children.length > 3) $('#toasts').firstElementChild.remove();
    setTimeout(() => el.remove(), type === 'error' ? 6000 : 3200);
  }

  // ------------------------------------------------------------------ modal
  function modal({ title, body = '', ok = 'OK', danger = false, submit }) {
    const dialog = $('#modal');
    $('#modal-title').textContent = title;
    $('#modal-content').innerHTML = body;
    $('#modal-error').textContent = '';
    const okBtn = $('#modal-ok');
    okBtn.textContent = ok;
    okBtn.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;
    okBtn.disabled = false;
    return new Promise(resolve => {
      const form = $('#modal-form');
      const finish = value => { form.onsubmit = null; dialog.onclose = null; if (dialog.open) dialog.close(); resolve(value); };
      form.onsubmit = async event => {
        event.preventDefault();
        if (!submit) return finish(true);
        okBtn.disabled = true;
        try { finish(await submit(form) ?? true); }
        catch (error) { $('#modal-error').textContent = error.message; okBtn.disabled = false; }
      };
      // The close event arrives late, when a follow-up dialog may already be open.
      dialog.onclose = () => { if (!dialog.open) finish(false); };
      $('[data-action="modal-cancel"]').onclick = () => finish(false);
      dialog.showModal();
      const input = $('input', dialog);
      if (input) { input.focus(); input.select(); }
    });
  }

  // ------------------------------------------------------------------ data
  async function loadBuckets() {
    state.buckets = await api('/api/buckets');
    renderNav();
  }

  async function loadTree() {
    [state.tree, state.deploy] = await Promise.all([
      api(bucketApi(state.bucket, '/files')), api(bucketApi(state.bucket, '/deploy'))]);
  }

  function nodeAt(pieces) {
    let items = state.tree || [];
    for (const piece of pieces) {
      const dir = items.find(item => item.type === 'directory' && item.name === piece);
      if (!dir) return null;
      items = dir.children;
    }
    return items;
  }

  function flatten(items, out = []) {
    for (const item of items) {
      out.push(item);
      if (item.type === 'directory') flatten(item.children, out);
    }
    return out;
  }

  const treeStats = items => flatten(items).reduce((acc, item) => {
    if (item.type === 'file') { acc.files++; acc.size += item.size; }
    return acc;
  }, { files: 0, size: 0 });

  // ------------------------------------------------------------------ routing
  function parseHash() {
    const parts = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean).map(decodeURIComponent);
    if (parts[0] === 'b' && parts[1]) return { bucket: parts[1], path: parts.slice(2) };
    return { bucket: null, path: [] };
  }

  function go(bucket, path = []) {
    location.hash = bucket ? `#/b/${[bucket, ...path].map(encodeURIComponent).join('/')}` : '#/';
  }

  async function route() {
    const { bucket, path } = parseHash();
    const changedBucket = bucket !== state.bucket;
    state.bucket = bucket;
    state.path = path;
    state.selected.clear();
    if (changedBucket) state.filter = '';
    $('#app').classList.remove('nav-open');
    renderNav();
    if (!bucket) return renderOverview();
    if (changedBucket || !state.tree) {
      state.tree = state.deploy = null;
      renderBucket();
      try { await loadTree(); }
      catch (error) { toast(error.message, 'error'); go(null); return; }
    }
    if (!nodeAt(path)) { go(bucket); return; }
    renderBucket();
  }

  // ------------------------------------------------------------------ sidebar
  function renderNav() {
    const term = $('#bucket-filter').value.trim().toLowerCase();
    const list = state.buckets.filter(b => b.name.includes(term));
    $('#nav-count').textContent = state.buckets.length || '';
    $('#nav-buckets').innerHTML = list.length
      ? list.map(b => `
        <a class="nav-item ${b.name === state.bucket ? 'active' : ''}" href="#/b/${encodeURIComponent(b.name)}" title="${esc(b.name)}">
          <span class="dot ${b.hasIndex ? 'on' : ''}"></span><span class="nav-name">${esc(b.name)}</span>
        </a>`).join('')
      : `<div class="nav-empty">${state.buckets.length ? 'No match' : 'No buckets yet'}</div>`;
    $('[data-nav="overview"]').classList.toggle('active', !state.bucket);
  }

  // ------------------------------------------------------------------ overview
  function renderOverview() {
    document.title = 'Buckets';
    $('#topbar-title').textContent = 'Overview';
    const totals = state.buckets.reduce((acc, b) => {
      acc.files += b.files; acc.size += b.size; acc.live += b.hasIndex ? 1 : 0; return acc;
    }, { files: 0, size: 0, live: 0 });
    $('#view').innerHTML = `
      <div class="page-head">
        <div><h1>Overview</h1><p>Every bucket is a static site served at <code>/b/&lt;name&gt;/</code> or through an NGINX domain.</p></div>
        <div class="page-actions"><button class="btn btn-primary" data-action="new-bucket">${icon('plus')} New bucket</button></div>
      </div>
      <div class="stats">
        <div class="stat"><small>Buckets</small><strong>${state.buckets.length}</strong></div>
        <div class="stat"><small>Published sites</small><strong>${totals.live}</strong></div>
        <div class="stat"><small>Files</small><strong>${totals.files.toLocaleString()}</strong></div>
        <div class="stat"><small>Storage used</small><strong>${formatSize(totals.size)}</strong></div>
      </div>
      <div class="section-title"><h2>Buckets</h2></div>
      <div class="cards">
        ${state.buckets.map(b => `
          <a class="card" href="#/b/${encodeURIComponent(b.name)}">
            <div class="card-top">
              <span class="card-icon">${icon('bucket')}</span>
              <div class="card-name"><strong>${esc(b.name)}</strong><small>/b/${esc(b.name)}/</small></div>
            </div>
            <div class="card-meta">
              <span>${plural(b.files, 'file')} · ${formatSize(b.size)}</span>
              <span class="badge ${b.hasIndex ? 'badge-live' : 'badge-idle'}">${b.hasIndex ? 'Live' : 'Placeholder'}</span>
            </div>
          </a>`).join('')}
        <button class="card card-new" type="button" data-action="new-bucket">${icon('plus')} Create a bucket</button>
      </div>`;
  }

  // ------------------------------------------------------------------ bucket view
  function sortItems(items) {
    const { key, dir } = state.sort;
    return [...items].sort((a, b) => {
      if (a.type !== b.type) return a.type === 'directory' ? -1 : 1;
      if (key === 'size') return ((a.size ?? -1) - (b.size ?? -1)) * dir || a.name.localeCompare(b.name);
      if (key === 'modified') return ((a.modified || 0) - (b.modified || 0)) * dir;
      return a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }) * dir;
    });
  }

  function visibleItems() {
    const items = nodeAt(state.path) || [];
    if (!state.filter) return sortItems(items);
    const term = state.filter.toLowerCase();
    const base = state.path.join('/');
    const pool = flatten(items);
    return sortItems(pool.filter(item => item.name.toLowerCase().includes(term) && (!base || item.path.startsWith(base + '/'))));
  }

  function rowHtml(item) {
    const isDir = item.type === 'directory';
    const [kind, glyph] = isDir ? ['folder', 'folder'] : fileKind(item.name);
    const checked = state.selected.has(item.path);
    const display = state.filter ? item.path.slice(state.path.length ? state.path.join('/').length + 1 : 0) : item.name;
    const isIndex = !isDir && item.path === 'index.html';
    const nameLink = isDir
      ? `<button type="button" data-open-dir="${esc(item.path)}">${esc(display)}</button>`
      : `<a href="${esc(publicUrl(state.bucket, item.path))}" target="_blank" rel="noopener">${esc(display)}</a>`;
    const count = isDir ? treeStats(item.children).files : 0;
    return `
      <tr class="${checked ? 'selected' : ''}" data-path="${esc(item.path)}" data-type="${item.type}">
        <td class="col-check"><input type="checkbox" data-select ${checked ? 'checked' : ''} aria-label="Select ${esc(item.name)}"></td>
        <td class="col-name"><div class="name-cell"><span class="ficon ${kind}">${icon(glyph)}</span>${nameLink}${isIndex ? '<span class="tag-index">Site entry</span>' : ''}</div></td>
        <td class="col-size">${isDir ? plural(count, 'file') : formatSize(item.size)}</td>
        <td class="col-date">${formatDate(item.modified)}</td>
        <td class="col-actions"><div class="row-actions">
          ${isDir ? '' : `<a class="icon-btn hide-sm" href="${esc(publicUrl(state.bucket, item.path))}" target="_blank" rel="noopener" title="Open" aria-label="Open ${esc(item.name)}">${icon('external')}</a>`}
          <button class="icon-btn hide-sm" type="button" data-action="copy-link" title="Copy public link" aria-label="Copy link to ${esc(item.name)}">${icon('link')}</button>
          <button class="icon-btn" type="button" data-action="rename" title="Rename or move" aria-label="Rename ${esc(item.name)}">${icon('edit')}</button>
          <button class="icon-btn danger" type="button" data-action="delete" title="Delete" aria-label="Delete ${esc(item.name)}">${icon('trash')}</button>
        </div></td>
      </tr>`;
  }

  function sortHeader(key, label, cls) {
    const active = state.sort.key === key;
    const arrow = active ? (state.sort.dir > 0 ? ' ↑' : ' ↓') : '';
    return `<th class="${cls} sortable" data-sort="${key}" aria-sort="${active ? (state.sort.dir > 0 ? 'ascending' : 'descending') : 'none'}">${label}${arrow}</th>`;
  }

  function renderBucket() {
    const name = state.bucket;
    const info = state.buckets.find(b => b.name === name) || { name, hasIndex: false };
    const live = state.tree ? state.tree.some(i => i.type === 'file' && i.name === 'index.html') : info.hasIndex;
    const stats = state.tree ? treeStats(state.tree) : { files: info.files || 0, size: info.size || 0 };
    document.title = `${name} · Buckets`;
    $('#topbar-title').textContent = name;

    const crumbs = [`<a href="#/b/${encodeURIComponent(name)}">${esc(name)}</a>`];
    state.path.forEach((piece, i) => {
      const isLast = i === state.path.length - 1;
      const target = [name, ...state.path.slice(0, i + 1)].map(encodeURIComponent).join('/');
      crumbs.push(icon('chevron', 'icon sep'));
      crumbs.push(isLast ? `<span class="current">${esc(piece)}</span>` : `<a href="#/b/${target}">${esc(piece)}</a>`);
    });
    if (!state.path.length) crumbs[0] = `<span class="current">${esc(name)}</span>`;

    let tableHtml;
    if (!state.tree) {
      tableHtml = '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>';
    } else {
      const items = visibleItems();
      if (!items.length && !state.filter) {
        tableHtml = `
          <div class="empty dropzone">
            ${icon('upload', 'icon-xl')}
            <strong>${state.path.length ? 'This folder is empty' : 'This bucket is empty'}</strong>
            <span>Drag files or folders here${state.path.length ? '' : ', starting with an <code>index.html</code>'}.</span>
            <div class="page-actions">
              <button class="btn btn-primary" data-action="pick-files">${icon('upload')} Upload files</button>
              <button class="btn" data-action="pick-folder">${icon('folder-up')} Upload folder</button>
            </div>
          </div>`;
      } else if (!items.length) {
        tableHtml = `<div class="empty"><strong>No matches</strong><span>Nothing here matches “${esc(state.filter)}”.</span></div>`;
      } else {
        const allChecked = items.every(i => state.selected.has(i.path));
        const bulk = state.selected.size ? `
          <div class="bulkbar">${plural(state.selected.size, 'item')} selected<span class="spacer"></span>
            <button class="btn btn-sm" data-action="clear-selection">Clear</button>
            <button class="btn btn-sm btn-danger" data-action="delete-selected">${icon('trash')} Delete</button>
          </div>` : '';
        tableHtml = `${bulk}
          <table class="files">
            <thead><tr>
              <th class="col-check"><input type="checkbox" data-select-all ${allChecked ? 'checked' : ''} aria-label="Select all"></th>
              ${sortHeader('name', 'Name', 'col-name')}
              ${sortHeader('size', 'Size', 'col-size')}
              ${sortHeader('modified', 'Modified', 'col-date')}
              <th class="col-actions"></th>
            </tr></thead>
            <tbody>${items.map(rowHtml).join('')}</tbody>
          </table>`;
      }
    }

    const hadFocus = document.activeElement && document.activeElement.id === 'file-filter';
    $('#view').innerHTML = `
      <div class="page-head">
        <div>
          <h1>${esc(name)} <span class="badge ${live ? 'badge-live' : 'badge-idle'}">${live ? 'Live' : 'Placeholder'}</span></h1>
          <div class="url-pill">
            <span>${esc(publicUrl(name))}</span>
            <button class="icon-btn" type="button" data-action="copy-bucket-link" title="Copy link" aria-label="Copy bucket link">${icon('link')}</button>
            <a class="icon-btn" href="${esc(publicUrl(name))}" target="_blank" rel="noopener" title="Open site" aria-label="Open site">${icon('external')}</a>
          </div>
        </div>
        <div class="page-actions">
          <button class="btn" data-action="new-folder" title="New folder">${icon('folder-plus')}<span class="btn-label">New folder</span></button>
          <button class="btn" data-action="pick-folder" title="Upload folder">${icon('folder-up')}<span class="btn-label">Upload folder</span></button>
          <button class="btn btn-primary" data-action="pick-files" title="Upload files">${icon('upload')}<span class="btn-label">Upload files</span></button>
        </div>
      </div>
      <div class="toolbar">
        <nav class="crumbs" aria-label="Folder path">${crumbs.join('')}</nav>
        <label class="filter">${icon('search')}<input id="file-filter" type="search" placeholder="Search files" value="${esc(state.filter)}" aria-label="Search files"></label>
      </div>
      <div class="panel">${tableHtml}</div>
      <p class="hint">${plural(stats.files, 'file')} · ${formatSize(stats.size)} · Tip: drop files or whole folders anywhere on this page to upload them into the current folder.</p>
      ${state.path.length ? '' : deploysHtml()}
      ${state.path.length ? '' : `<div class="danger-zone">
        <div><strong>Delete bucket</strong><p>Removes <code>${esc(name)}</code> and every file in it. Its URL stops working.</p></div>
        <button class="btn" data-action="delete-bucket">${icon('trash')} Delete bucket</button>
      </div>`}`;
    if (hadFocus) { const input = $('#file-filter'); input.focus(); input.setSelectionRange(input.value.length, input.value.length); }
  }

  async function refreshBucket() {
    try {
      await Promise.all([loadTree(), loadBuckets()]);
      if (!nodeAt(state.path)) { go(state.bucket); return; }
      for (const path of [...state.selected]) if (!flatten(state.tree).some(i => i.path === path)) state.selected.delete(path);
      renderBucket();
    } catch (error) { toast(error.message, 'error'); }
  }

  // ------------------------------------------------------------------ actions
  async function newBucket() {
    const name = await modal({
      title: 'Create a bucket',
      body: `<p>The name becomes part of the public URL: <code>/b/<span id="nb-preview">name</span>/</code></p>
        <label class="field">Bucket name<input name="name" placeholder="my-site" autocomplete="off" spellcheck="false" required maxlength="63">
        <small>3–63 lowercase letters, numbers and hyphens.</small></label>`,
      ok: 'Create bucket',
      submit: async form => {
        const value = form.elements.name.value.trim();
        await api('/api/buckets', { method: 'POST', json: { name: value } });
        return value;
      },
    });
    if (!name) return;
    await loadBuckets();
    toast(`Bucket ${name} created`);
    go(name);
  }

  async function newFolder() {
    const created = await modal({
      title: 'New folder',
      body: `<p>Creates a folder in <code>/${esc(state.path.join('/'))}</code>.</p><label class="field">Folder name<input name="folder" placeholder="assets" autocomplete="off" required></label>`,
      ok: 'Create folder',
      submit: async form => {
        const value = form.elements.folder.value.trim();
        const result = await api(bucketApi(state.bucket, '/folders'), { method: 'POST', json: { path: [...state.path, value].join('/') } });
        return result.path;
      },
    });
    if (!created) return;
    await refreshBucket();
    go(state.bucket, created.split('/'));
  }

  async function renameItem(path, type) {
    const result = await modal({
      title: `Rename ${type === 'directory' ? 'folder' : 'file'}`,
      body: `<p>Change the name, or include folders (like <code>assets/${esc(path.split('/').pop())}</code>) to move it. Paths are relative to the bucket root.</p>
        <label class="field">New path<input name="to" value="${esc(path)}" autocomplete="off" spellcheck="false" required></label>`,
      ok: 'Save',
      submit: async form => {
        const to = form.elements.to.value.trim().replace(/^\/+/, '');
        if (to === path) return 'same';
        await api(bucketApi(state.bucket, '/move'), { method: 'POST', json: { from: path, to } });
        return to;
      },
    });
    if (!result || result === 'same') return;
    toast('Saved');
    state.selected.delete(path);
    refreshBucket();
  }

  async function deletePaths(paths) {
    const items = flatten(state.tree).filter(i => paths.includes(i.path));
    const folders = items.filter(i => i.type === 'directory');
    const fileCount = items.filter(i => i.type === 'file').length + folders.reduce((n, f) => n + treeStats(f.children).files, 0);
    const label = items.length === 1 ? `“${items[0].name}”` : plural(items.length, 'item');
    const ok = await modal({
      title: `Delete ${label}?`,
      body: `<p>${folders.length && fileCount ? `This deletes ${plural(fileCount, 'file')}, including everything inside the selected folder${folders.length > 1 ? 's' : ''}. ` : folders.length ? `${folders.length > 1 ? 'These folders are' : 'This folder is'} empty. ` : ''}This cannot be undone.</p>`,
      ok: 'Delete',
      danger: true,
      submit: async () => {
        // Delete deepest first so nested selections don't 404.
        const ordered = [...items].sort((a, b) => b.path.length - a.path.length);
        for (const item of ordered) {
          const query = item.type === 'directory' ? '?recursive=1' : '';
          try { await api(bucketApi(state.bucket, `/files/${enc(item.path)}${query}`), { method: 'DELETE' }); }
          catch (error) { if (error.message !== 'Not found') throw error; }
        }
        return true;
      },
    });
    if (!ok) return;
    paths.forEach(p => state.selected.delete(p));
    toast(items.length === 1 ? `Deleted ${items[0].name}` : `Deleted ${plural(items.length, 'item')}`);
    refreshBucket();
  }

  async function deleteBucket() {
    const name = state.bucket;
    const stats = state.tree ? treeStats(state.tree) : { files: 0 };
    const ok = await modal({
      title: `Delete bucket ${name}?`,
      body: `<p>${stats.files ? `This permanently deletes ${plural(stats.files, 'file')}. ` : ''}Any domain pointing at <code>/b/${esc(name)}/</code> will stop working.</p>
        <label class="field">Type <code>${esc(name)}</code> to confirm<input name="confirm" autocomplete="off" spellcheck="false" required></label>`,
      ok: 'Delete bucket',
      danger: true,
      submit: async form => {
        if (form.elements.confirm.value.trim() !== name) throw new Error('The name does not match.');
        await api(bucketApi(name, `?confirm=${encodeURIComponent(name)}`), { method: 'DELETE' });
        return true;
      },
    });
    if (!ok) return;
    toast(`Bucket ${name} deleted`);
    state.tree = null;
    await loadBuckets();
    go(null);
  }

  async function copy(text, done = 'Link copied') {
    try { await navigator.clipboard.writeText(text); toast(done); }
    catch { window.prompt('Copy this text', text); }
  }

  // ------------------------------------------------------------------ deploys
  function releaseLabel(release) {
    if (release.by === 'github') return `${release.repository} · ${release.ref} · ${release.commit.slice(0, 7)}`;
    return release.by === 'key' ? 'Deploy key' : 'Uploaded in the dashboard';
  }

  function deploysHtml() {
    const d = state.deploy;
    if (!d) return '';
    const open = d.mode !== 'closed';
    const badge = !d.available ? 'Off' : { closed: 'Closed', github: 'GitHub', key: 'Key' }[d.mode];
    const text = !d.available ? 'Set DEPLOY_URL on the server to allow deploys. See the README.'
      : d.mode === 'github' ? `Only ${d.repository}, ${d.refType === 'tag' ? 'version tags' : 'branch'} ${d.ref}, can deploy here.${d.confirmed ? '' : ' Waiting for its first deploy.'}`
      : d.mode === 'key' ? 'Anyone with this bucket’s key can deploy here.'
      : 'Only you can change files, from this dashboard or with the admin key.';
    const row = (release, live) => `<li><span>${esc(releaseLabel(release))}<small>${esc(formatDate(release.time))}</small></span>
      ${live ? '<span class="badge badge-live">Live</span>' : `<button class="btn btn-sm" data-action="restore-release" data-release="${esc(release.id)}">Restore</button>`}</li>`;
    const rows = [...(d.current ? [row(d.current, true)] : []), ...d.releases.map(r => row(r, false))];
    return `<section class="panel deploys">
      <div class="deploys-head">
        <div><strong>Deploys</strong> <span class="badge ${d.available && open ? 'badge-live' : 'badge-idle'}">${badge}</span><p>${esc(text)}</p></div>
        <div class="deploys-actions">
          ${d.workflow ? '<button class="btn" data-action="show-workflow">Show workflow</button>' : ''}
          ${d.available && d.mode === 'key' ? '<button class="btn" data-action="new-deploy-key">Replace key</button>' : ''}
          ${d.available ? '<button class="btn" data-action="deploy-settings">Change</button>' : ''}
        </div>
      </div>
      ${rows.length ? `<ul class="releases">${rows.join('')}</ul>` : ''}
    </section>`;
  }

  async function saveDeploy(bucket, json) {
    const result = await api(bucketApi(bucket, '/deploy'), { method: 'PUT', json });
    const { key } = result;
    delete result.key;
    if (state.bucket === bucket) { state.deploy = result; renderBucket(); }
    return key || true;
  }

  async function showKey(key) {
    if (typeof key !== 'string') return;
    const wanted = await modal({
      title: 'Copy the deploy key',
      body: `<p>This key is shown only once. In the site’s GitHub repository, add it as an Actions secret named <code>BUCKETS_DEPLOY_KEY</code>.</p>
        <label class="field">Key<input value="${esc(key)}" readonly></label>`,
      ok: 'Copy key',
    });
    if (wanted) copy(key, 'Key copied');
  }

  async function deploySettings() {
    const bucket = state.bucket;
    const d = state.deploy;
    const option = (value, label, current) => `<option value="${value}" ${value === current ? 'selected' : ''}>${label}</option>`;
    const pending = modal({
      title: `Deploys to ${bucket}`,
      body: `<label class="field">Who can deploy<select name="mode">
          ${option('closed', 'Nobody (closed)', d.mode)}${option('github', 'One GitHub repository', d.mode)}${option('key', 'Anyone with a key', d.mode)}</select></label>
        <div data-for="github">
          <label class="field">Repository<input name="repository" value="${esc(d.repository || '')}" placeholder="owner/name" autocomplete="off" spellcheck="false"></label>
          <label class="field">Deploy from<select name="refType">${option('branch', 'A branch', d.refType)}${option('tag', 'Version tags', d.refType)}</select></label>
          <label class="field">Branch or tag<input name="ref" value="${esc(d.ref || 'main')}" autocomplete="off" spellcheck="false">
          <small>For example main, or v* for every version tag.</small></label>
        </div>
        <p class="hint">Each deploy replaces all files in this bucket. Earlier versions are kept so you can restore them.</p>`,
      ok: 'Save',
      submit: form => {
        const { mode, repository, refType, ref } = form.elements;
        return saveDeploy(bucket, { mode: mode.value, repository: repository.value, refType: refType.value, ref: ref.value });
      },
    });
    const form = $('#modal-form');
    const sync = () => { $('[data-for="github"]', form).hidden = form.elements.mode.value !== 'github'; };
    form.elements.mode.onchange = sync;
    form.elements.refType.onchange = () => {
      const { refType, ref } = form.elements;
      if (refType.value === 'tag' && ref.value === 'main') ref.value = 'v*';
      else if (refType.value === 'branch' && ref.value === 'v*') ref.value = 'main';
    };
    sync();
    const key = await pending;
    if (!key) return;
    toast('Deploy settings saved');
    showKey(key);
  }

  async function newDeployKey() {
    const bucket = state.bucket;
    const key = await modal({
      title: 'Replace the deploy key?',
      body: '<p>The current key stops working straight away.</p>',
      ok: 'Replace key',
      danger: true,
      submit: () => saveDeploy(bucket, { mode: 'key', newKey: true }),
    });
    if (key) showKey(key);
  }

  async function showWorkflow() {
    const text = state.deploy.workflow;
    const wanted = await modal({
      title: 'GitHub workflow',
      body: `<p>Save this in the site’s repository as <code>.github/workflows/deploy.yml</code>.</p>
        <label class="field">Workflow<textarea readonly spellcheck="false">${esc(text)}</textarea></label>`,
      ok: 'Copy workflow',
    });
    if (wanted) copy(text, 'Workflow copied');
  }

  async function restoreRelease(id) {
    const bucket = state.bucket;
    const release = state.deploy.releases.find(r => r.id === id);
    const ok = await modal({
      title: 'Restore this version?',
      body: `<p>${esc(releaseLabel(release))}, ${esc(formatDate(release.time))}, goes live now. The current version is kept.</p>`,
      ok: 'Restore',
      submit: () => api(bucketApi(bucket, '/deploy/restore'), { method: 'POST', json: { id } }),
    });
    if (!ok) return;
    toast('Version restored');
    refreshBucket();
  }

  // ------------------------------------------------------------------ uploads
  const uploads = { queue: [], active: 0, total: 0, done: 0, failed: 0, bytes: 0, sent: 0 };
  const CONCURRENCY = 3;

  async function enqueue(entries) {
    // entries: [{ file, rel }] where rel is the path relative to the drop root.
    if (!state.bucket || !entries.length) return;
    const bucket = state.bucket;
    const base = state.path;
    const tooBig = entries.filter(e => e.file.size > MAX_UPLOAD);
    const ok = entries.filter(e => e.file.size <= MAX_UPLOAD && serverName(e.file.name));
    if (tooBig.length) toast(`${plural(tooBig.length, 'file')} skipped: over the ${MAX_UPLOAD / 1048576} MB limit`, 'error');
    if (!ok.length) return;

    const existing = new Set(flatten(state.tree || []).filter(i => i.type === 'file').map(i => i.path));
    const jobs = ok.map(({ file, rel }) => {
      const dirs = rel.split('/').slice(0, -1).map(serverName).filter(Boolean);
      const folder = [...base, ...dirs].join('/');
      const target = [folder, serverName(file.name)].filter(Boolean).join('/');
      return { file, bucket, folder, target, progress: 0, status: 'queued' };
    });
    const replacing = jobs.filter(j => existing.has(j.target));
    if (replacing.length) {
      const go_ = await modal({
        title: `Replace ${plural(replacing.length, 'file')}?`,
        body: `<p>${replacing.length === 1 ? `<code>${esc(replacing[0].target)}</code> already exists` : `${plural(replacing.length, 'file')} already exist`} in this bucket and will be overwritten.</p>`,
        ok: 'Replace',
      });
      if (!go_) return;
    }

    if (uploads.active === 0 && uploads.queue.length === 0) {
      Object.assign(uploads, { total: 0, done: 0, failed: 0, bytes: 0, sent: 0 });
      $('#uploads-list').innerHTML = '';
    }
    for (const job of jobs) {
      job.el = document.createElement('li');
      job.el.innerHTML = `<span class="u-name" title="${esc(job.target)}">${esc(job.target)}</span><span class="u-state">Waiting</span><span class="u-bar"><span></span></span>`;
      $('#uploads-list').append(job.el);
      uploads.queue.push(job);
      uploads.total++;
      uploads.bytes += job.file.size;
    }
    $('#uploads').hidden = false;
    updateUploadPanel();
    pump();
  }

  function updateUploadPanel() {
    const finished = uploads.done + uploads.failed;
    const running = finished < uploads.total;
    $('#uploads-title').textContent = running
      ? `Uploading ${finished + 1 > uploads.total ? uploads.total : finished + 1} of ${uploads.total}`
      : uploads.failed ? `${uploads.done} uploaded, ${uploads.failed} failed` : `${plural(uploads.done, 'file')} uploaded`;
    const pct = uploads.bytes ? Math.min(100, (uploads.sent / uploads.bytes) * 100) : 100;
    $('#uploads-bar').style.width = `${running ? pct : 100}%`;
  }

  function pump() {
    while (uploads.active < CONCURRENCY && uploads.queue.length) {
      const job = uploads.queue.shift();
      uploads.active++;
      send(job).finally(() => {
        uploads.active--;
        updateUploadPanel();
        if (uploads.queue.length) pump();
        else if (uploads.active === 0) uploadsFinished(job.bucket);
      });
    }
  }

  function send(job) {
    return new Promise(resolve => {
      const xhr = new XMLHttpRequest();
      const data = new FormData();
      data.append('path', job.folder);
      data.append('file', job.file, job.file.name);
      const stateEl = $('.u-state', job.el);
      const bar = $('.u-bar span', job.el);
      let last = 0;
      xhr.upload.onprogress = event => {
        if (!event.lengthComputable) return;
        const sent = Math.min(event.loaded, job.file.size);
        uploads.sent += sent - last; last = sent;
        const pct = Math.round((event.loaded / event.total) * 100);
        bar.style.width = `${pct}%`;
        stateEl.textContent = `${pct}%`;
        updateUploadPanel();
      };
      xhr.onload = () => {
        uploads.sent += job.file.size - last;
        if (xhr.status >= 200 && xhr.status < 300) {
          uploads.done++;
          bar.style.width = '100%';
          stateEl.textContent = 'Done';
          stateEl.classList.add('done');
        } else {
          if (xhr.status === 401) location.href = '/login';
          let message = xhr.statusText || 'Upload failed';
          try { message = JSON.parse(xhr.responseText).error || message; } catch { /* not JSON */ }
          fail(message);
        }
        resolve();
      };
      xhr.onerror = () => { uploads.sent += job.file.size - last; fail('Network error'); resolve(); };
      function fail(message) {
        uploads.failed++;
        stateEl.textContent = 'Failed';
        stateEl.classList.add('error');
        job.el.insertAdjacentHTML('beforeend', `<span class="u-err">${esc(message)}</span>`);
      }
      stateEl.textContent = '0%';
      xhr.open('POST', bucketApi(job.bucket, '/upload'));
      xhr.setRequestHeader('X-CSRF-Token', CSRF);
      xhr.send(data);
    });
  }

  function uploadsFinished(bucket) {
    updateUploadPanel();
    if (uploads.failed) toast(`${plural(uploads.failed, 'upload')} failed`, 'error');
    else toast(`${plural(uploads.done, 'file')} uploaded`);
    if (bucket === state.bucket) refreshBucket(); else loadBuckets();
    if (!uploads.failed) setTimeout(() => { if (!uploads.active && !uploads.queue.length) $('#uploads').hidden = true; }, 4000);
  }

  // Walk dropped folders with the File System Entry API.
  function readAllEntries(reader) {
    return new Promise((resolve, reject) => {
      const all = [];
      const next = () => reader.readEntries(batch => {
        if (!batch.length) resolve(all); else { all.push(...batch); next(); }
      }, reject);
      next();
    });
  }

  async function walkEntry(entry, prefix, out) {
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      out.push({ file, rel: prefix + file.name });
    } else if (entry.isDirectory) {
      const children = await readAllEntries(entry.createReader());
      if (!children.length) out.push({ dir: prefix + entry.name });
      for (const child of children) await walkEntry(child, `${prefix}${entry.name}/`, out);
    }
  }

  async function entriesFromDrop(dataTransfer) {
    const items = [...(dataTransfer.items || [])].filter(i => i.kind === 'file');
    const roots = items.map(i => (i.webkitGetAsEntry ? i.webkitGetAsEntry() : null));
    if (roots.length && roots.every(Boolean)) {
      const out = [];
      for (const root of roots) await walkEntry(root, '', out);
      return out;
    }
    return [...dataTransfer.files].map(file => ({ file, rel: file.name }));
  }

  async function handleEntries(entries) {
    const files = entries.filter(e => e.file);
    // Recreate empty folders that a drop contained, so structure is kept.
    const emptyDirs = entries.filter(e => e.dir);
    for (const { dir } of emptyDirs) {
      const pieces = dir.split('/').map(serverName).filter(Boolean);
      try { await api(bucketApi(state.bucket, '/folders'), { method: 'POST', json: { path: [...state.path, ...pieces].join('/') } }); }
      catch { /* already there */ }
    }
    if (files.length) enqueue(files);
    else if (emptyDirs.length) refreshBucket();
  }

  // ------------------------------------------------------------------ events
  document.addEventListener('click', event => {
    const target = event.target.closest('[data-action], [data-open-dir], [data-sort]');
    if (!target) return;
    const row = target.closest('tr[data-path]');
    if (target.dataset.openDir) return go(state.bucket, target.dataset.openDir.split('/'));
    if (target.dataset.sort) {
      const key = target.dataset.sort;
      state.sort = { key, dir: state.sort.key === key ? -state.sort.dir : (key === 'name' ? 1 : -1) };
      return renderBucket();
    }
    switch (target.dataset.action) {
      case 'new-bucket': return newBucket();
      case 'new-folder': return newFolder();
      case 'pick-files': return $('#pick-files').click();
      case 'pick-folder': return $('#pick-folder').click();
      case 'copy-bucket-link': return copy(publicUrl(state.bucket));
      case 'copy-link': return copy(publicUrl(state.bucket, row.dataset.path + (row.dataset.type === 'directory' ? '/' : '')));
      case 'rename': return renameItem(row.dataset.path, row.dataset.type);
      case 'delete': return deletePaths([row.dataset.path]);
      case 'delete-selected': return deletePaths([...state.selected]);
      case 'clear-selection': state.selected.clear(); return renderBucket();
      case 'delete-bucket': return deleteBucket();
      case 'deploy-settings': return deploySettings();
      case 'new-deploy-key': return newDeployKey();
      case 'show-workflow': return showWorkflow();
      case 'restore-release': return restoreRelease(target.dataset.release);
      case 'close-uploads': $('#uploads').hidden = true; return;
      case 'open-sidebar': return $('#app').classList.add('nav-open');
      case 'close-sidebar': return $('#app').classList.remove('nav-open');
    }
  });

  document.addEventListener('change', event => {
    const el = event.target;
    if (el.matches('[data-select]')) {
      const path = el.closest('tr').dataset.path;
      if (el.checked) state.selected.add(path); else state.selected.delete(path);
      renderBucket();
    } else if (el.matches('[data-select-all]')) {
      const items = visibleItems();
      if (el.checked) items.forEach(i => state.selected.add(i.path)); else items.forEach(i => state.selected.delete(i.path));
      renderBucket();
    } else if (el.id === 'pick-files') {
      enqueue([...el.files].map(file => ({ file, rel: file.name })));
      el.value = '';
    } else if (el.id === 'pick-folder') {
      enqueue([...el.files].map(file => ({ file, rel: file.webkitRelativePath || file.name })));
      el.value = '';
    }
  });

  document.addEventListener('input', event => {
    if (event.target.id === 'file-filter') { state.filter = event.target.value.trim(); renderBucket(); }
    else if (event.target.id === 'bucket-filter') renderNav();
    else if (event.target.name === 'name' && $('#nb-preview')) {
      const value = event.target.value = event.target.value.toLowerCase().replace(/[^a-z0-9-]/g, '-');
      $('#nb-preview').textContent = value || 'name';
    }
  });

  let dragDepth = 0;
  const hasFiles = event => [...(event.dataTransfer?.types || [])].includes('Files');
  window.addEventListener('dragenter', event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth++;
    if (state.bucket) {
      $('#drop-target-label').textContent = `${state.bucket}/${state.path.join('/')}${state.path.length ? '/' : ''}`;
      $('#drop-overlay').hidden = false;
    }
  });
  window.addEventListener('dragover', event => { if (hasFiles(event)) { event.preventDefault(); event.dataTransfer.dropEffect = state.bucket ? 'copy' : 'none'; } });
  window.addEventListener('dragleave', () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) $('#drop-overlay').hidden = true; });
  window.addEventListener('drop', async event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    $('#drop-overlay').hidden = true;
    if (!state.bucket) { toast('Open a bucket first, then drop files into it', 'error'); return; }
    try { handleEntries(await entriesFromDrop(event.dataTransfer)); }
    catch (error) { toast(error.message, 'error'); }
  });

  document.addEventListener('keydown', event => {
    if (event.key === '/' && !event.target.closest('input, textarea') && $('#file-filter')) {
      event.preventDefault(); $('#file-filter').focus();
    }
  });

  window.addEventListener('hashchange', route);

  // ------------------------------------------------------------------ start
  (async () => {
    try { await loadBuckets(); }
    catch (error) { toast(error.message, 'error'); }
    route();
  })();
})();
