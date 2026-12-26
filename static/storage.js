/* Storage controls are optional on older backends and never start collection. */
const StoragePanel = (() => {
  function create({api, getSelected, isBusy, refresh}) {
    const $ = id => document.getElementById(id);
    const el = (tag, text) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; return n; };
    const size = n => {
      n = Math.max(0, Number(n) || 0);
      return n < 1024 ? `${Math.round(n)} B` : n < 1024 ** 2 ? `${(n / 1024).toFixed(1)} KiB`
        : n < 1024 ** 3 ? `${(n / 1024 ** 2).toFixed(2)} MiB` : `${(n / 1024 ** 3).toFixed(2)} GiB`;
    };
    let current = null, dirty = false, pending = false, shown = '', dialogMode = 'preview';
    ['storage-demand', 'storage-days', 'storage-versions', 'storage-cache'].forEach(id => $(id).addEventListener('change', () => { dirty = true; }));
    function controls() {
      const busy = pending || Boolean(current?.running) || isBusy();
      for (const id of ['storage-preview', 'storage-preview-all', 'storage-probe', 'storage-clear', 'storage-confirm', 'storage-compress', 'storage-offload', 'storage-usage'])
        if ($(id)) $(id).disabled = busy;
      $('storage-probe').disabled = busy || !getSelected();
      $('storage-compress-pause').disabled = pending || !current?.running || current.operation !== 'compress';
      $('storage-save').disabled = pending || Boolean(current?.running);
    }
    async function send(path, body) {
      if (pending) return;
      pending = true; controls();
      try { const result = await api(path, body); update(result.storage); await refresh(); return result; }
      catch (error) { $('storage-message').textContent = error.message; }
      finally { pending = false; controls(); }
    }
    function update(value) {
      $('storage-options').hidden = !value;
      if (!value) return;
      current = value;
      if (!dirty) {
        $('storage-demand').checked = value.settings.zip_on_demand;
        $('storage-days').value = String(value.settings.zip_keep_days);
        $('storage-versions').value = String(value.settings.backup_versions);
        $('storage-cache').value = String(value.settings.cache_gb);
      }
      $('storage-cache-status').textContent = `试读缓存 ${size(value.cache.bytes)} / ${size(value.cache.limit_bytes)}；网盘客户端自身缓存和上传临时文件另计。`;
      $('storage-message').textContent = value.message || '';
      if (value.running) { $('storage-result').replaceChildren(); $('storage-review').hidden = true; }
      const result = value.result;
      if (result && !value.running && value.finished_at && shown !== String(value.finished_at)) {
        shown = String(value.finished_at); $('storage-result').replaceChildren();
        if (value.operation === 'preview') {
          const list = el('ul');
          for (const item of result.items) list.append(el('li', `@${item.username}：${size(item.bytes)}`));
          $('storage-result').append(el('p', `可释放 ${size(result.bytes)}，共 ${result.items.length} 个 ZIP；跳过 ${result.skipped} 个未满足条件的文件。`), list);
          $('storage-review').hidden = !result.items.length;
        } else {
          $('storage-review').hidden = true;
          const texts = {
            cleanup: `实际释放 ${size(result.bytes)}。需要时可重新生成 ZIP。`,
            compress: `本轮无损压缩释放 ${size(result.saved_bytes)}；${result.errors?.length || 0} 项未完成。新网页自动压缩，媒体原件保持不变。`,
            offload_local: `已核验 ${result.collections_verified || 0} 个网盘恢复包，释放本地合集 ${size(result.bytes_freed)}、本地备份缓存 ${size(result.backup_bytes_freed)}（合计 ${size(result.total_bytes_freed)}）。`,
            disk_usage: `本地合集 ${size(result.collections_bytes)}（其中媒体 ${size(result.media_bytes)}、网页快照 ${size(result.raw_bytes)}、ZIP ${size(result.zip_bytes)}）· 本地备份 ${size(result.backup_bytes)} · 合计 ${size(result.total_bytes)}（${Number(result.files || 0).toLocaleString()} 个文件）。`,
          };
          if (texts[value.operation]) $('storage-result').textContent = texts[value.operation];
          if (value.operation === 'probe') for (const item of result.files) {
            const p = el('p', item.verified ? `${item.kind === 'video' ? '视频' : '图片'} ${size(item.bytes)}：校验通过，${item.seconds} 秒${item.cache_hit ? '（缓存命中）' : ''}。` : `试读未完成：${item.error}`);
            if (item.verified) {
              const a = el('a', '打开试读文件');
              a.href = '/api/cloud-media/' + encodeURIComponent(result.username) + '/' + item.path.split('/').map(encodeURIComponent).join('/');
              a.target = '_blank'; a.rel = 'noopener'; p.append(a);
            }
            $('storage-result').append(p);
          }
        }
      }
      controls();
    }
    $('storage-save').addEventListener('click', async () => {
      const result = await send('/api/storage/settings', {
        zip_on_demand: $('storage-demand').checked, zip_keep_days: Number($('storage-days').value),
        backup_versions: Number($('storage-versions').value), cache_gb: Number($('storage-cache').value),
      });
      if (result) { dirty = false; update(result.storage); }
    });
    for (const [id, body] of [['storage-usage', {operation: 'disk_usage'}], ['storage-preview', {operation: 'preview'}], ['storage-preview-all', {operation: 'preview', all_exports: true}],
        ['storage-clear', {operation: 'clear_cache'}], ['storage-compress', {operation: 'compress'}], ['storage-compress-pause', {operation: 'pause_compression'}]])
      $(id)?.addEventListener('click', () => send('/api/storage/action', body));
    $('storage-probe').addEventListener('click', () => { if (getSelected() && !isBusy()) return send('/api/storage/action', {operation: 'probe', username: getSelected()}); });
    const openDialog = (mode, title, desc, label) => {
      dialogMode = mode; $('storage-confirm-title').textContent = title; $('storage-confirm-description').textContent = desc;
      $('storage-confirm').textContent = label; $('storage-dialog').showModal();
    };
    $('storage-offload').addEventListener('click', () => {
      if (!isBusy() && !pending && !current?.running) openDialog('offload', '释放已备份到网盘的本地文件',
        '将逐个核验网盘备份目录（如 H:\\时光集备份）中的恢复包完整性，校验通过后删除本地已备份的图片、视频、原始网页及本地备份缓存以释放电脑空间；保留帖子正文、数据库索引与在线网盘回读功能。请确认网盘客户端已正常同步。', '确认释放本地已备份文件');
    });
    $('storage-review').addEventListener('click', () => {
      if (current?.operation === 'preview' && current.result?.items.length) openDialog('preview', '释放生成的 ZIP',
        `将删除清单中的 ${current.result.items.length} 个生成的 ZIP，预计释放 ${size(current.result.bytes)}。保留原始媒体、数据库、离线页面和恢复备份。以后下载合集需要重新打包。`, '确认释放这些 ZIP');
    });
    $('storage-cancel').addEventListener('click', () => $('storage-dialog').close());
    $('storage-confirm').addEventListener('click', () => {
      if (dialogMode === 'offload') { $('storage-dialog').close(); return send('/api/storage/action', {operation: 'offload_local', confirm_offload_local: true}); }
      const id = current?.result?.id;
      if (id && current.operation === 'preview') { $('storage-dialog').close(); return send('/api/storage/action', {operation: 'cleanup', plan_id: id, confirm_zip_only: true}); }
    });
    return {update};
  }
  return {create};
})();
