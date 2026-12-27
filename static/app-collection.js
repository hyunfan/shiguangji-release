/* Collection panel: library list, selected collection, new-files center, identity and delete dialogs. */
(() => {
  'use strict';
  const App = window.ShiguangjiApp;
  const {
    state, $, el, isInstagram, linkedNames, aliasText, api, displayName,
    statusBadge, formatBytes, safeMediaUrl, sourceLabel, error, responses,
  } = App;
  function choose(handle, automatic = false) {
    state.selected = handle; state.selectedPosts = null; state.selectedCollecting = false;
    state.selectedSummary = null; state.collectionNewFiles = []; state.collectionNewTotal = 0;
    state.lastUpdate = ''; state.loadSequence++;
    $('collection-new-files-btn').hidden = true;
    if (!automatic || !state.inputEdited) {
      $('username').value = isInstagram(handle) ? handle.slice(11) : handle;
      $('platform').value = isInstagram(handle) ? 'instagram' : 'x';
      App.platformControls(); state.inputEdited = false; state.closeAddOnLoad = Boolean(handle);
    }
    $('more-actions').open = false;
    if (!handle) $('add-account').open = true;
    App.discoveryControl();
    $('collection').hidden = true; $('welcome').hidden = false;
    if (handle) try { localStorage.setItem('wayback-selected', handle); } catch {}
  }
  function collectionIdentity(identity) {
    const names = linkedNames(identity), element = $('collection-identity'), note = $('collection-alias-status');
    element.hidden = !names.length;
    element.textContent = names.length
      ? '同一账号的其他用户名：' + names.map(a => '@' + a.username + (a.state === 'reused' ? '（逐条核对作者）' : '')).join('、') + '。继续整理会一起检索并复用本地资料。' : '';
    note.hidden = !identity || isInstagram(state.selected);
    note.textContent = identity ? aliasText(identity?.search || {}, identity) : '';
  }
  function applyLibraryFilter() {
    const q = ($('library-filter').value || '').trim().toLowerCase();
    for (const child of $('library').children) {
      if (child.tagName !== 'button' && child.tagName !== 'BUTTON') continue;
      const haystack = (child._filterKey || child.textContent || '').toLowerCase();
      child.hidden = Boolean(q && !haystack.includes(q));
    }
  }
  function updatePinButton() {
    const btn = $('pin-collection-btn');
    const pinned = Boolean(state.selected && state.pinned.has(state.selected));
    btn.classList.toggle('pinned', pinned);
    btn.textContent = pinned ? '★' : '☆';
    btn.setAttribute('aria-label', pinned ? '取消置顶收藏' : '置顶收藏此博主');
    btn.title = pinned ? '取消置顶收藏' : '置顶收藏此博主';
  }
  function updateFillIncompleteButton() {
    const btn = $('fill-incomplete-btn');
    const plat = App.inputPlatform();
    const matches = (state.libraryItems || []).filter(m => (plat === 'instagram' ? isInstagram(m.username) : !isInstagram(m.username)) && (m.counts?.missing || 0) > 0);
    btn.hidden = !state.supportsQueue || !matches.length;
    if (matches.length) btn.textContent = `填入有缺失媒体的合集（${Math.min(100, matches.length)} 个）`;
  }
  function renderLibraryList() {
    const items = [...(state.libraryItems || [])], sort = $('library-sort').value || 'recent';
    if (sort === 'saved') items.sort((a, b) => (b.counts?.saved || 0) - (a.counts?.saved || 0));
    else if (sort === 'missing') items.sort((a, b) => (b.counts?.missing || 0) - (a.counts?.missing || 0));
    else if (sort === 'name') items.sort((a, b) => displayName(a.username).localeCompare(displayName(b.username)));
    if (state.pinned.size) items.sort((a, b) => Number(state.pinned.has(b.username)) - Number(state.pinned.has(a.username)));
    const list = $('library'); list.replaceChildren();
    if (!items.length) list.append(el('p', 'hint', '整理后的合集会保存在这里。'));
    items.forEach(m => {
      const b = el('button', 'library-item' + (m.username === state.selected ? ' active' : ''));
      const top = el('div', 'library-item-top');
      const label = el('strong');
      if (state.pinned.has(m.username)) label.append(el('span', 'pin-star', '★'));
      label.append(document.createTextNode ? document.createTextNode((isInstagram(m.username) ? '' : 'X ') + displayName(m.username)) : el('span', '', (isInstagram(m.username) ? '' : 'X ') + displayName(m.username)));
      top.append(label);
      if (m.task_summary) { const badge = el('span'); statusBadge(badge, m.task_summary); top.append(badge); }
      const sub = el('div', 'library-item-sub');
      sub.append(el('span', '', `${m.counts.posts} 条帖子 · ${m.task_summary ? m.task_summary.result_label : App.resultStatus(m)}`));
      if (Number(m.new_files_count) > 0) sub.append(el('span', 'new-dot', `+${m.new_files_count} 新`));
      b.append(top, sub);
      const names = linkedNames(m.identity);
      if (names.length) b.append(el('span', 'library-identity', '同一账号 · ' + names.map(a => '@' + a.username).join('、')));
      b._filterKey = [m.username, displayName(m.username), ...names.map(a => a.username)].join(' ').toLowerCase();
      b.addEventListener('click', () => select(m.username));
      list.append(b);
    });
    applyLibraryFilter();
    updateFillIncompleteButton();
  }
  async function library() {
    const sequence = ++state.librarySequence, generation = state.cacheGeneration, items = await api('/api/collections');
    if (sequence !== state.librarySequence || generation !== state.cacheGeneration) return null;
    state.libraryItems = items;
    renderLibraryList();
    return items;
  }
  async function select(handle) {
    choose(handle);
    try { await load(); if (state.selected === handle) await library(); }
    catch (e) { if (state.selected === handle) { state.needsCollections = true; error(e.message); } }
  }
  async function load() {
    if (!state.selected) return;
    const handle = state.selected, sequence = ++state.loadSequence, generation = state.cacheGeneration;
    const m = await api('/api/collection/' + encodeURIComponent(handle) + (state.supportsPagination ? '?view=summary' : ''));
    if (handle !== state.selected || sequence !== state.loadSequence || generation !== state.cacheGeneration) return;
    if (!m) { $('collection').hidden = true; $('welcome').hidden = false; return; }
    state.selectedPosts = m.counts?.posts; state.selectedCollecting = Boolean(m.collecting);
    state.selectedSummary = m.task_summary || null; const empty = state.selectedPosts === 0; App.discoveryControl();
    if (state.closeAddOnLoad) { $('add-account').open = false; state.closeAddOnLoad = false; }
    $('welcome').hidden = true; $('collection').hidden = false;
    updatePinButton();
    const newFiles = Array.isArray(m.last_run?.new_media_files) ? m.last_run.new_media_files : [];
    const newTotal = Math.max(newFiles.length, Number(m.last_run?.new_media_total) || 0);
    state.collectionNewFiles = newFiles; state.collectionNewTotal = newTotal;
    const newBtn = $('collection-new-files-btn');
    newBtn.hidden = !newFiles.length;
    if (newFiles.length) newBtn.textContent = `本次新增 ${newTotal} 个文件`;
    const offline = $('offline-link');
    offline.href = '/collections/' + handle + '/index.html';
    offline.textContent = m.collecting ? '打开上次保存的离线版' : empty ? '查看空清单（0 条内容）' : '打开离线版';
    offline.classList.toggle('disabled', m.offline_ready === false);
    offline.setAttribute('aria-disabled', String(m.offline_ready === false));
    if (m.offline_ready === false) { offline.removeAttribute('href'); offline.textContent = m.collecting ? '暂停或结束后生成离线版' : '离线版待生成'; }
    const zip = $('zip-link');
    zip.href = '/download/' + handle;
    zip.classList.toggle('disabled', !m.zip_ready); zip.classList.toggle('primary', false); zip.classList.toggle('secondary', true);
    zip.setAttribute('aria-disabled', String(!m.zip_ready));
    zip.textContent = m.zip_ready ? (empty ? '导出空清单 ZIP（0 条内容）' : '下载合集 ↓')
      : m.collecting ? (empty ? '尚无内容，正在查询' : '整理结束后可下载') : (empty ? '空清单 ZIP 需要更新' : '合集需要更新');
    $('rebuild-zip').hidden = m.zip_ready || m.collecting;
    $('rebuild-zip').textContent = m.zip_on_demand ? '生成下载包' : empty ? '更新空清单 ZIP' : '重新生成 ZIP';
    if (m.zip_on_demand && !m.zip_ready && !m.collecting) zip.textContent = '需要时生成 ZIP';
    if (state.selectedSummary) {
      const preferBrowse = state.selectedSummary.recommended_action === 'browse';
      zip.classList.toggle('primary', preferBrowse && m.zip_ready);
      zip.classList.toggle('secondary', !preferBrowse || !m.zip_ready);
    }
    $('collection-subtitle').textContent = `最近整理 · ${m.updated_at.slice(0, 16).replace('T', ' ')} UTC`;
    collectionIdentity(m.identity);
    const revision = (m.content_revision || m.updated_at) + JSON.stringify(m.task_summary || null);
    if (state.lastUpdate !== revision) {
      Gallery.show(m, '/collections/' + handle + '/', state.supportsPagination ? async params => {
        const page = await api('/api/posts/' + encodeURIComponent(handle) + '?' + new URLSearchParams(params));
        if (page.stale && state.selected === handle) { state.lastUpdate = ''; await load(); }
        return page;
      } : null);
      state.lastUpdate = revision;
    }
  }
  function triggerControlEvent(node, type) {
    if (!node) return;
    if (typeof Event !== 'undefined' && node.dispatchEvent) node.dispatchEvent(new Event(type));
    else node.fire?.(type);
  }
  async function locatePost(handle, targetId) {
    if ($('new-files-dialog').open) $('new-files-dialog').close();
    if ($('media-hub-dialog').open) $('media-hub-dialog').close();
    if (handle && state.selected !== handle) await select(handle);
    const typeFilter = $('type-filter'), monthFilter = $('month-filter'), search = $('search');
    if (typeFilter && typeFilter.value !== 'all') typeFilter.value = 'all';
    if (monthFilter && monthFilter.value !== 'all') monthFilter.value = 'all';
    if (targetId && typeof Gallery !== 'undefined' && typeof Gallery.setViewMode === 'function') {
      Gallery.setViewMode('timeline', targetId);
    } else if (search && targetId) {
      search.value = targetId;
      triggerControlEvent(search, 'input');
    }
    $('collection').scrollIntoView?.({behavior: 'smooth', block: 'start'});
  }
  function collapsePairedCovers(items, defaultHandle = '') {
    const videoKeys = new Set();
    const coverPoster = new Map();
    for (const it of items) {
      const h = it.handle || defaultHandle;
      if (!it.asset_key) continue;
      const ak = it.asset_key;
      if (it.kind === 'video') videoKeys.add(ak);
      else if (it.is_cover && !coverPoster.has(h + '|' + ak)) coverPoster.set(h + '|' + ak, it.path);
    }
    const result = [], seenSha = new Set(), seenAk = new Set();
    for (const it of items) {
      const h = it.handle || defaultHandle;
      const ak = it.asset_key || '';
      if (it.is_cover && ak && videoKeys.has(ak)) continue;
      if (ak) {
        if (seenAk.has(ak)) continue;
        seenAk.add(ak);
      }
      const sha = typeof it.sha256 === 'string' && /^[a-f0-9]{64}$/i.test(it.sha256) ? it.sha256.toLowerCase() : '';
      const fileHash = !sha && typeof it.path === 'string' ? (it.path.match(/_([0-9a-f]{12})\.[a-z0-9]+$/i)?.[1]?.toLowerCase() || '') : '';
      const digest = sha ? sha.slice(0, 12) : fileHash;
      if (digest && Number(it.bytes) > 0) {
        const sk = digest + ':' + it.bytes;
        if (seenSha.has(sk)) continue;
        seenSha.add(sk);
      }
      if (it.kind === 'video' && !it.poster_path && ak && coverPoster.has(h + '|' + ak)) {
        result.push({...it, poster_path: coverPoster.get(h + '|' + ak)});
      } else {
        result.push(it);
      }
    }
    return result;
  }
  function renderNewFiles() {
    const modal = state.newFilesModal;
    if (!modal) return;
    const {mode, handle, items: rawItems, total, filter, account} = modal;
    const items = collapsePairedCovers(rawItems, handle);
    const isAll = mode === 'recent' || mode === 'saved';
    const acctCounts = new Map();
    if (isAll) for (const it of items) acctCounts.set(it.handle, (acctCounts.get(it.handle) || 0) + 1);
    const accounts = [...acctCounts.entries()].map(([h, c]) => ({handle: h, count: c}));
    const scoped = isAll && account !== 'all' ? items.filter(it => it.handle === account) : items;
    const images = scoped.filter(it => it.kind !== 'video').length;
    const videos = scoped.filter(it => it.kind === 'video').length;
    $('new-files-mode-bar').hidden = !isAll || !state.supportsRecentSaved;
    $('new-files-mode-recent').classList.toggle('active', mode === 'recent');
    $('new-files-mode-saved').classList.toggle('active', mode === 'saved');
    $('new-files-title').textContent = mode === 'saved' ? '最近落盘媒体' : mode === 'recent' ? '最近新增文件' : `${displayName(handle)} · 本次新增 ${total} 个文件`;
    $('new-files-summary').textContent = items.length
      ? `图片 ${images} · 视频 ${videos}` + (total > items.length ? ` · 当前展示最近 ${items.length} 个` : '')
      : (mode === 'saved' ? '本地 media 目录暂未发现已下载的媒体文件。' : '后续查询或队列运行下载到新媒体后，会自动汇总展示在这里；也可切换到“最近落盘媒体”查看全库最新保存的文件。');
    const acctSelect = $('new-files-account-filter');
    const showAccountSelect = isAll && Array.isArray(accounts) && accounts.length > 1;
    acctSelect.hidden = !showAccountSelect;
    if (showAccountSelect && acctSelect._renderedKey !== JSON.stringify(accounts)) {
      acctSelect.replaceChildren();
      const allOpt = el('option', '', `全部博主（${items.length}）`);
      allOpt.value = 'all';
      acctSelect.append(allOpt);
      for (const a of accounts) {
        const opt = el('option', '', `${displayName(a.handle)}（${a.count}）`);
        opt.value = a.handle;
        acctSelect.append(opt);
      }
      acctSelect._renderedKey = JSON.stringify(accounts);
    }
    if (showAccountSelect) acctSelect.value = account;
    const tabMap = [
      ['new-files-filter-all', 'all', `全部（${scoped.length}）`],
      ['new-files-filter-image', 'image', `图片（${images}）`],
      ['new-files-filter-video', 'video', `视频（${videos}）`],
    ];
    for (const [id, key, label] of tabMap) {
      const btn = $(id);
      btn.textContent = label;
      btn.classList.toggle('active', filter === key);
    }
    const filtered = scoped.filter(it => filter === 'all' || (filter === 'video' ? it.kind === 'video' : it.kind !== 'video'));
    const dlZip = $('new-files-download-zip');
    dlZip.hidden = !state.supportsDownloadNewFiles || !filtered.length;
    if (!dlZip.hidden) {
      const query = `mode=${encodeURIComponent(mode)}&kind=${encodeURIComponent(filter)}&account=${encodeURIComponent(isAll ? account : 'all')}`
        + (mode === 'single' && handle ? `&handle=${encodeURIComponent(handle)}` : '');
      dlZip.href = '/api/download-new-files?' + query;
      dlZip.textContent = `打包下载（${Math.min(300, filtered.length)}）↓`;
    }
    const grid = $('new-files-grid');
    grid.replaceChildren();
    const emptyBox = $('new-files-empty');
    emptyBox.hidden = filtered.length > 0;
    const emptyText = emptyBox.children[0];
    if (emptyText) emptyText.textContent = items.length ? '当前筛选下没有新增文件。' : '还没有记录到新下载的文件；下次查找下载到新图片或视频后会自动出现在这里。';
    $('new-files-show-saved').hidden = filtered.length > 0 || !state.selected;
    for (const item of filtered) {
      const itemHandle = item.handle || handle;
      const url = safeMediaUrl(itemHandle, item.path);
      if (!url) continue;
      const filename = item.path.split('/').pop() || 'media';
      const card = el('article', 'new-file-card');
      const media = el('div', 'new-file-media');
      if (item.kind === 'video') {
        const video = el('video');
        video.src = url; video.controls = true; video.preload = 'metadata'; video.playsInline = true;
        const posterUrl = item.poster_path ? safeMediaUrl(itemHandle, item.poster_path) : '';
        if (posterUrl) video.poster = posterUrl;
        media.append(video);
      } else {
        const link = el('a', 'new-file-preview');
        link.href = url; link.target = '_blank'; link.rel = 'noopener';
        const img = el('img');
        img.src = url; img.loading = 'lazy';
        img.alt = item.is_cover ? '视频封面' : '本次新增图片';
        link.append(img);
        media.append(link);
      }
      if (item.is_cover) media.append(el('span', 'new-file-badge', '视频封面'));
      else if (item.kind === 'video') media.append(el('span', 'new-file-badge', '视频'));
      const dl = el('a', 'media-download', '下载 ↓');
      dl.href = url; dl.download = filename;
      media.append(dl);
      const body = el('div', 'new-file-body');
      if (isAll) body.append(el('div', 'new-file-account', displayName(itemHandle)));
      const meta = el('div', 'new-file-meta');
      meta.append(el('span', 'source-tag', sourceLabel(item.source, item.reused)));
      const sizeText = formatBytes(item.bytes);
      if (sizeText) meta.append(el('span', '', '· ' + sizeText));
      if (item.created_at) meta.append(el('span', '', '· ' + String(item.created_at).slice(0, 10)));
      body.append(meta);
      if (item.text) body.append(el('p', 'new-file-snippet', item.text));
      const footer = el('div', 'new-file-actions');
      const postRef = item.shortcode || item.post_id || '';
      footer.append(el('span', '', postRef ? '#' + postRef : filename));
      if (postRef) {
        const locate = el('button', 'text-button locate-post', '定位到帖子');
        locate.type = 'button';
        locate.addEventListener('click', () => locatePost(itemHandle, postRef));
        footer.append(locate);
      }
      body.append(footer);
      card.append(media, body);
      grid.append(card);
    }
  }
  function openNewFiles(handle, items, total = 0) {
    const valid = (Array.isArray(items) ? items : []).filter(it => it && safeMediaUrl(handle, it.path))
      .map(it => ({...it, handle}));
    if (!handle || !valid.length) return;
    state.newFilesSeq = (state.newFilesSeq || 0) + 1;
    state.newFilesModal = {mode: 'single', handle, items: valid, total: Math.max(valid.length, Number(total) || 0), filter: 'all', account: 'all', accounts: []};
    renderNewFiles();
    $('new-files-dialog').showModal();
  }
  async function loadNewFilesFeed(mode) {
    const seq = (state.newFilesSeq = (state.newFilesSeq || 0) + 1);
    state.newFilesModal = null;
    const endpoint = mode === 'saved' ? '/api/recent-saved-media' : '/api/recent-new-files';
    $('new-files-title').textContent = mode === 'saved' ? '最近落盘媒体' : '最近新增文件';
    $('new-files-summary').textContent = '正在读取…';
    $('new-files-grid').replaceChildren();
    $('new-files-empty').hidden = true;
    $('new-files-download-zip').hidden = true;
    $('new-files-account-filter').hidden = true;
    $('new-files-mode-bar').hidden = !state.supportsRecentSaved;
    $('new-files-mode-recent').classList.toggle('active', mode === 'recent');
    $('new-files-mode-saved').classList.toggle('active', mode === 'saved');
    if (!$('new-files-dialog').open) $('new-files-dialog').showModal();
    try {
      const data = await api(endpoint);
      if (seq !== state.newFilesSeq) return;
      const raw = Array.isArray(data?.items) ? data.items : [];
      const valid = raw.filter(it => it && it.handle && safeMediaUrl(it.handle, it.path));
      const counts = new Map();
      for (const it of valid) counts.set(it.handle, (counts.get(it.handle) || 0) + 1);
      const accounts = [...counts.entries()].map(([h, c]) => ({handle: h, count: c}));
      state.newFilesModal = {mode, handle: '', items: valid, total: Math.max(valid.length, Number(data?.total) || 0), filter: 'all', account: 'all', accounts};
      renderNewFiles();
    } catch (e) {
      if (seq !== state.newFilesSeq) return;
      $('new-files-summary').textContent = '读取媒体清单失败：' + e.message;
    }
  }
  async function openRecentNewFiles() {
    if (!state.supportsRecentNewFiles) return;
    const initialMode = state.recentNewFilesCount === 0 && state.supportsRecentSaved ? 'saved' : 'recent';
    return loadNewFilesFeed(initialMode);
  }
  function mediaHubQuery(offset, limit) {
    const q = ($('hub-search').value || '').trim();
    const kind = $('hub-kind').value || 'all';
    const account = $('hub-account').value || 'all';
    const source = $('hub-source').value || 'all';
    const sort = $('hub-sort').value || 'newest_post';
    const dedupe = $('hub-dedupe').checked ? '1' : '0';
    return `q=${encodeURIComponent(q)}&kind=${encodeURIComponent(kind)}&account=${encodeURIComponent(account)}`
      + `&source=${encodeURIComponent(source)}&sort=${encodeURIComponent(sort)}&dedupe=${dedupe}`
      + `&offset=${encodeURIComponent(String(offset))}&limit=${encodeURIComponent(String(limit))}`;
  }
  function renderMediaHubStats(summary) {
    const box = $('hub-stats');
    box.replaceChildren();
    if (!summary) return;
    const cards = [
      ['合集总数', String(summary.collections || 0), '已建档账号'],
      ['已汇总媒体', String(summary.total_media || 0), `图片 ${summary.images || 0} · 视频 ${summary.videos || 0}`],
      ['去重独立文件', String(summary.unique_media || 0), summary.duplicate_items ? `跨博主重复 ${summary.duplicate_items}` : '无跨博主重复'],
      ['媒体总占用', formatBytes(summary.total_bytes) || '0 B', `原始链接 ${summary.sources?.live_cdn || 0} · CC ${summary.sources?.common_crawl || 0}`],
      ['全库待补全', String(summary.missing_total || 0), '可在队列一键补全'],
    ];
    for (const [label, value, sub] of cards) {
      const card = el('div', 'hub-stat');
      card.append(el('span', '', label), el('strong', '', value), el('small', '', sub));
      box.append(card);
    }
  }
  function renderMediaHubAccounts(accounts) {
    const sel = $('hub-account');
    const key = JSON.stringify((accounts || []).map(a => [a.handle, a.media]));
    if (state.mediaHub.accountsKey === key) return;
    const current = sel.value || 'all';
    sel.replaceChildren();
    const allOpt = el('option', '', `全部博主（${(accounts || []).length}）`);
    allOpt.value = 'all';
    sel.append(allOpt);
    for (const a of (accounts || [])) {
      const opt = el('option', '', `${displayName(a.handle)}（${a.media}）`);
      opt.value = a.handle;
      sel.append(opt);
    }
    sel.value = (accounts || []).some(a => a.handle === current) ? current : 'all';
    state.mediaHub.accountsKey = key;
  }
  function renderMediaHubCard(item) {
    const url = safeMediaUrl(item.handle, item.path);
    if (!url) return null;
    const filename = item.path.split('/').pop() || 'media';
    const card = el('article', 'new-file-card');
    const media = el('div', 'new-file-media');
    if (item.kind === 'video') {
      const video = el('video');
      video.src = url; video.controls = true; video.preload = 'metadata'; video.playsInline = true;
      const posterUrl = item.poster_path ? safeMediaUrl(item.handle, item.poster_path) : '';
      if (posterUrl) video.poster = posterUrl;
      media.append(video);
    } else {
      const link = el('a', 'new-file-preview');
      link.href = url; link.target = '_blank'; link.rel = 'noopener';
      const img = el('img');
      img.src = url; img.loading = 'lazy';
      img.alt = item.is_cover ? '视频封面' : '媒体文件';
      link.append(img);
      media.append(link);
    }
    if (item.is_cover) media.append(el('span', 'new-file-badge', '视频封面'));
    else if (item.kind === 'video') media.append(el('span', 'new-file-badge', '视频'));
    const dl = el('a', 'media-download', '下载 ↓');
    dl.href = url; dl.download = filename;
    media.append(dl);
    const body = el('div', 'new-file-body');
    body.append(el('div', 'new-file-account', displayName(item.handle)));
    const meta = el('div', 'new-file-meta');
    meta.append(el('span', 'source-tag', sourceLabel(item.source, false)));
    const sizeText = formatBytes(item.bytes);
    if (sizeText) meta.append(el('span', '', '· ' + sizeText));
    if (item.created_at) meta.append(el('span', '', '· ' + String(item.created_at).slice(0, 10)));
    if (Number(item.duplicate_count) > 1) {
      const dup = el('span', 'dup-badge', `含 ${item.duplicate_count} 处同文件`);
      if (Array.isArray(item.duplicate_handles) && item.duplicate_handles.length) {
        dup.title = '同时出现于：' + item.duplicate_handles.map(displayName).join('、');
      }
      meta.append(dup);
    }
    body.append(meta);
    if (item.text) body.append(el('p', 'new-file-snippet', item.text));
    const footer = el('div', 'new-file-actions');
    const postRef = item.shortcode || item.post_id || '';
    footer.append(el('span', '', postRef ? '#' + postRef : filename));
    if (postRef) {
      const locate = el('button', 'text-button locate-post', '定位到帖子');
      locate.type = 'button';
      locate.addEventListener('click', () => locatePost(item.handle, postRef));
      footer.append(locate);
    }
    body.append(footer);
    card.append(media, body);
    return card;
  }
  async function loadMediaHub(append = false) {
    if (!state.supportsMediaHub) return;
    const hub = state.mediaHub;
    const offset = append ? hub.offset : 0;
    const seq = ++hub.seq;
    hub.loading = true;
    const loadMoreBtn = $('hub-load-more');
    loadMoreBtn.disabled = true;
    if (!append) {
      $('hub-result-count').textContent = '正在汇总全库媒体…';
      $('hub-empty').hidden = true;
      $('hub-grid').replaceChildren();
    }
    try {
      const data = await api('/api/media-hub?' + mediaHubQuery(offset, 60));
      if (seq !== hub.seq) return;
      renderMediaHubStats(data.summary);
      renderMediaHubAccounts(data.accounts);
      const items = Array.isArray(data.items) ? data.items : [];
      const grid = $('hub-grid');
      if (!append) grid.replaceChildren();
      for (const item of items) {
        const card = renderMediaHubCard(item);
        if (card) grid.append(card);
      }
      hub.offset = offset + items.length;
      hub.total = Number(data.total) || 0;
      hub.hasMore = Boolean(data.has_more);
      $('hub-empty').hidden = hub.total > 0;
      $('hub-result-count').textContent = hub.total
        ? `筛选命中 ${hub.total} 项媒体 · 当前已展示 ${Math.min(hub.offset, hub.total)} 项`
        : '筛选命中 0 项媒体';
      loadMoreBtn.hidden = !hub.hasMore;
      loadMoreBtn.textContent = `加载更多（剩余 ${Math.max(0, hub.total - hub.offset)} 项）`;
      const exportLink = $('hub-export-zip');
      exportLink.hidden = hub.total === 0;
      if (hub.total > 0) {
        exportLink.href = '/api/media-hub/export?' + mediaHubQuery(0, 500);
        exportLink.textContent = `导出筛选 ZIP（最多 ${Math.min(500, hub.total)} 项）↓`;
      }
    } catch (e) {
      if (seq === hub.seq) $('hub-result-count').textContent = '读取全库媒体失败：' + e.message;
    } finally {
      if (seq === hub.seq) {
        hub.loading = false;
        loadMoreBtn.disabled = false;
      }
    }
  }
  async function openMediaHub() {
    if (!state.supportsMediaHub) return;
    if (!$('media-hub-dialog').open) $('media-hub-dialog').showModal();
    return loadMediaHub(false);
  }
  async function loadIdentity() {
    const target = state.identityTarget, info = await api('/api/identity/' + encodeURIComponent(target));
    if (target !== state.identityTarget || !$('identity-dialog').open) return;
    $('identity-title').textContent = '@' + target + ' 的历史用户名';
    $('identity-summary').textContent = info.status === 'verified' ? `数字账号 ID：${info.user_id}`
      : info.status === 'conflict' ? '这个用户名出现过多个数字账号 ID，暂不自动关联其他名字。'
      : '尚未找到这个账号的数字 ID；可先检查已保存快照，或继续整理新快照。';
    const search = info.search || {}, searchLabels = {
      searching: '旧用户名搜索进度已保存，仍有线索待查；继续任务时接着检查。', checked: '已完成本轮限定范围搜索；核实的名字会一起整理。',
      not_found: '本轮来源未提供可核实的其他用户名，继续整理新快照时仍会核对线索。',
      no_id: '本轮尚未查到数字账号 ID，无法可靠关联旧名。', conflict: '存在账号归属冲突，已停止自动关联。',
    };
    $('identity-search-status').textContent = search.state || search.errors ? aliasText(search, info)
      : (searchLabels[search.status] || '开始或继续查找与下载时，会自动搜索并核对历史用户名，无需手动填写。');
    const list = $('identity-list'), labels = {
      verified: '已核对 · 随整理一起检索', reused: '曾被其他账号使用 · 逐条核对作者，只归并属于此账号的帖子',
      candidate: '待核对 · 查到同一账号的证据后才归并', conflict: '归属冲突 · 暂不归并', excluded: '已停止检索',
    };
    list.replaceChildren();
    for (const alias of info.aliases || []) {
      const row = el('div', 'identity-row');
      row.append(el('strong', '', '@' + alias.username), el('p', 'hint', labels[alias.state] || '待核对'));
      for (const proof of (alias.evidence || []).slice(0, 2)) {
        if (proof.kind === 'current_profile' && !/^https:\/\/api\.fxtwitter\.com\/2\/profile\/(?:[A-Za-z0-9_]{1,15}|id:[0-9]{1,20})$/.test(proof.source || '')) continue;
        const link = el('a', 'identity-proof', proof.kind === 'current_profile' ? `查看当前公开资料 · ID ${proof.uid}` : `查看 ${proof.timestamp || '未知日期'} 快照证据 · ID ${proof.uid}`);
        link.target = '_blank'; link.rel = 'noopener';
        link.href = proof.kind === 'current_profile' ? proof.source : 'https://web.archive.org/web/' + encodeURIComponent(proof.timestamp || '*') + '/' + proof.source;
        row.append(link);
      }
      const button = el('button', 'secondary small', alias.state === 'excluded' ? '重新核对' : '停止检索此名');
      button.type = 'button'; button.disabled = state.jobRunning || state.identityBusy || state.connectionError;
      button.addEventListener('click', () => changeIdentity(alias.username, alias.state === 'excluded' ? 'candidate' : 'excluded'));
      row.append(button); list.append(row);
    }
    if (!(info.aliases || []).length) list.append(el('p', '', '暂未发现有证据关联的历史用户名。'));
    App.discoveryControl();
  }
  async function changeIdentity(alias, aliasState) {
    if (state.identityBusy || state.jobRunning || state.connectionError) return;
    state.identityBusy = true; App.discoveryControl();
    const target = state.identityTarget;
    try {
      await api('/api/identity', {username: target, alias, state: aliasState});
      if (state.identityTarget !== target) return;
      $('identity-input').value = '';
      $('identity-message').textContent = aliasState === 'excluded' ? '已停止检索此名，已保存内容仍保留。' : '已加入待核对名字；下次继续整理时会查找归属证据。';
      await loadIdentity();
    } catch (e) { $('identity-message').textContent = e.message; }
    finally { state.identityBusy = false; try { await loadIdentity(); } catch (e) { $('identity-message').textContent = e.message; } }
  }
  $('library-filter').addEventListener('input', applyLibraryFilter);
  $('library-sort').addEventListener('change', renderLibraryList);
  $('pin-collection-btn').addEventListener('click', () => {
    if (!state.selected) return;
    if (state.pinned.has(state.selected)) state.pinned.delete(state.selected);
    else state.pinned.add(state.selected);
    try { localStorage.setItem('wayback-pinned', JSON.stringify([...state.pinned])); } catch {}
    updatePinButton();
    renderLibraryList();
  });
  $('fill-incomplete-btn').addEventListener('click', () => {
    const plat = App.inputPlatform();
    const matches = (state.libraryItems || [])
      .filter(m => (plat === 'instagram' ? isInstagram(m.username) : !isInstagram(m.username)) && (m.counts?.missing || 0) > 0)
      .sort((a, b) => (b.counts?.missing || 0) - (a.counts?.missing || 0))
      .slice(0, 100);
    if (!matches.length) return;
    $('queue-input').value = matches.map(m => (isInstagram(m.username) ? m.username.slice(11) : m.username)).join('\n');
    $('queue-message').textContent = `已填入 ${matches.length} 个存在未恢复媒体的合集，点击“加入队列”即可按最新策略批量补全。`;
    $('queue-message').hidden = false;
  });
  $('new-files-mode-recent').addEventListener('click', () => loadNewFilesFeed('recent'));
  $('new-files-mode-saved').addEventListener('click', () => loadNewFilesFeed('saved'));
  $('new-files-close').addEventListener('click', () => { $('new-files-dialog').close(); });
  $('media-hub-close').addEventListener('click', () => { $('media-hub-dialog').close(); });
  $('hub-search').addEventListener('input', () => {
    clearTimeout(state.mediaHub.searchTimer);
    state.mediaHub.searchTimer = setTimeout(() => loadMediaHub(false), 200);
  });
  for (const id of ['hub-kind', 'hub-account', 'hub-source', 'hub-sort', 'hub-dedupe']) {
    $(id).addEventListener('change', () => loadMediaHub(false));
  }
  $('hub-load-more').addEventListener('click', () => { if (!state.mediaHub.loading && state.mediaHub.hasMore) loadMediaHub(true); });
  for (const [id, key] of [['new-files-filter-all', 'all'], ['new-files-filter-image', 'image'], ['new-files-filter-video', 'video']]) {
    $(id).addEventListener('click', () => {
      if (!state.newFilesModal) return;
      state.newFilesModal.filter = key;
      renderNewFiles();
    });
  }
  $('new-files-account-filter').addEventListener('change', () => {
    if (!state.newFilesModal) return;
    state.newFilesModal.account = $('new-files-account-filter').value || 'all';
    renderNewFiles();
  });
  $('new-files-show-saved').addEventListener('click', () => {
    $('new-files-dialog').close();
    const filter = $('type-filter');
    if (filter) {
      filter.value = 'saved';
      triggerControlEvent(filter, 'change');
    }
  });
  $('identity-button').addEventListener('click', async () => {
    if (!state.supportsIdentity || !state.selected || state.actionPending) return;
    state.identityTarget = state.selected; $('more-actions').open = false; $('identity-message').textContent = '';
    $('identity-list').replaceChildren(); $('identity-summary').textContent = '正在读取…'; $('identity-dialog').showModal();
    try { await loadIdentity(); } catch (e) { $('identity-summary').textContent = e.message; }
  });
  $('identity-close').addEventListener('click', () => { $('identity-dialog').close(); state.identityTarget = ''; });
  $('identity-form').addEventListener('submit', e => { e.preventDefault(); return changeIdentity($('identity-input').value.trim(), 'candidate'); });
  $('identity-scan').addEventListener('click', () => {
    if (state.jobRunning || state.actionPending || !state.identityTarget) return;
    const target = state.identityTarget; $('identity-dialog').close(); state.identityTarget = '';
    return App.action('/api/start', {username: target, mode: 'identity', max_minutes: 10, auto_continue: false});
  });
  $('delete-button').addEventListener('click', () => {
    if (!state.supportsDelete || !state.selected || state.actionPending || state.selectedCollecting || (state.jobRunning && state.jobHandle === state.selected)) return;
    $('more-actions').open = false; state.deleteTarget = state.selected;
    $('delete-title').textContent = '删除 ' + displayName(state.deleteTarget) + ' 的本地合集？';
    $('delete-description').textContent = `将删除 ${displayName(state.deleteTarget)} 的 ${state.selectedPosts || 0} 条帖子及其本地文件。`;
    $('delete-confirm').textContent = '确认删除 @' + state.deleteTarget;
    $('delete-error').hidden = true; $('delete-dialog').showModal();
  });
  $('delete-cancel').addEventListener('click', () => { if (!state.deleting) $('delete-dialog').close(); });
  $('delete-dialog').addEventListener('cancel', event => { if (state.deleting) event.preventDefault(); });
  $('delete-confirm').addEventListener('click', async () => {
    if (state.deleting || !state.deleteTarget) return;
    const target = state.deleteTarget; state.deleting = state.actionPending = true;
    $('delete-confirm').disabled = $('delete-cancel').disabled = true; $('delete-error').hidden = true;
    try {
      await api('/api/delete', {username: target, confirm_username: target});
      responses.clear(); state.cacheGeneration++; state.needsCollections = true; state.initialized = false; state.preferred = '';
      try { localStorage.removeItem('wayback-selected'); } catch {}
      if (state.selected === target) choose('');
      $('delete-dialog').close(); state.deleteTarget = '';
    } catch (e) { $('delete-error').textContent = e.message; $('delete-error').hidden = false; }
    finally {
      state.deleting = state.actionPending = false;
      $('delete-confirm').disabled = $('delete-cancel').disabled = false;
      await App.poll(true);
    }
  });
  Object.assign(App, {select, choose, library, load, openNewFiles, openRecentNewFiles, openMediaHub, loadMediaHub, renderNewFiles, applyLibraryFilter, updateFillIncompleteButton});
})();
