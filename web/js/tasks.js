/* ================= 任务记录 ================= */
let allTasks = [];
let taskPage = 1;
let taskPageSize = 20;
let taskSortDesc = true;
const MAX_TASK_HISTORY = 5000;
let taskHistoryLimit = 200;
let taskHistoryTotal = 0;
let taskLoadSequence = 0;

function _normTaskStatus(st){
  if (st === 'completed' || st === 'succeeded') return 'succeeded';
  if (st === 'processing' || st === 'running') return 'processing';
  if (st === 'queued' || st === 'pending') return 'queued';
  if (st === 'failed' || st === 'error') return 'failed';
  if (st === 'cancelled' || st === 'canceled') return 'cancelled';
  return st || '';
}

function updateTaskStats(ts){
  let done = 0, run = 0, queue = 0, fail = 0;
  for (const item of ts){
    const s = _normTaskStatus(item.status);
    if (s === 'succeeded') done++;
    else if (s === 'processing') run++;
    else if (s === 'queued') queue++;
    else if (s === 'failed') fail++;
  }
  if ($('tTotal')) $('tTotal').textContent = ts.length;
  if ($('tDone'))  $('tDone').textContent  = done;
  if ($('tRun'))   $('tRun').textContent   = run;
  if ($('tQueue')) $('tQueue').textContent = queue;
  if ($('tFail'))  $('tFail').textContent  = fail;
}

function getFilteredTasks(){
  const q = ($('taskSearch')?.value || '').trim().toLowerCase();
  const st = $('taskStatusFilter')?.value || '';
  const kind = $('taskKindFilter')?.value || '';
  const dFrom = $('taskDateFrom')?.value || '';
  const dTo = $('taskDateTo')?.value || '';
  const fromTs = dFrom ? new Date(dFrom + 'T00:00:00').getTime() / 1000 : 0;
  const toTs = dTo ? new Date(dTo + 'T23:59:59').getTime() / 1000 : 0;

  const hasFilter = !!(q || st || kind || dFrom || dTo);
  if ($('taskFilterReset')) $('taskFilterReset').style.display = hasFilter ? '' : 'none';

  const list = allTasks.filter(item => {
    if (st && _normTaskStatus(item.status) !== st) return false;
    if (kind && (item.kind || '') !== kind) return false;
    if (fromTs && (item.created_at || 0) < fromTs) return false;
    if (toTs && (item.created_at || 0) > toTs) return false;
    if (q){
      const accountLabel = accounts.find(a => a.id === item.account)?.label || '';
      const akName = (item.api_key_id && typeof _apiKeys !== 'undefined' && Array.isArray(_apiKeys))
        ? (_apiKeys.find(k => k.id === item.api_key_id)?.name || '') : '';
      const hay = `${item.id || ''} ${item.batch_id || ''} ${item.prompt || ''} ${item.account || ''} ${accountLabel} ${item.api_key_id || ''} ${akName} ${item.error || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  list.sort((a, b) => {
    const da = a.created_at || 0, db = b.created_at || 0;
    return taskSortDesc ? (db - da) : (da - db);
  });
  return { list, hasFilter };
}

function renderTasks(){
  const { list, hasFilter } = getFilteredTasks();
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / taskPageSize));
  if (taskPage > pages) taskPage = pages;
  const start = (taskPage - 1) * taskPageSize;
  const slice = list.slice(start, start + taskPageSize);

  if ($('taskSortArrow')) $('taskSortArrow').textContent = taskSortDesc ? '↓' : '↑';
  if ($('taskPagerInfo')){
    $('taskPagerInfo').textContent = hasFilter
      ? (LANG === 'en' ? `Showing ${total} of ${allTasks.length} tasks` : `筛选出 ${total} / ${allTasks.length} 条任务`)
      : (LANG === 'en' ? `${total} tasks total` : `共 ${total} 条任务`);
  }

  // Render pagination buttons
  if ($('taskPagerBtns')){
    const btns = [];
    btns.push(`<button type="button" class="pg-btn" ${taskPage <= 1 ? 'disabled' : ''} onclick="goTaskPage(${taskPage - 1})" aria-label="上一页">‹</button>`);
    const winStart = Math.max(1, Math.min(taskPage - 2, pages - 4));
    const winEnd = Math.min(pages, winStart + 4);
    if (winStart > 1) btns.push(`<button type="button" class="pg-btn" onclick="goTaskPage(1)">1</button>${winStart > 2 ? '<span class="pg-dots">…</span>' : ''}`);
    for (let p = winStart; p <= winEnd; p++){
      btns.push(`<button type="button" class="pg-btn ${p === taskPage ? 'active' : ''}" onclick="goTaskPage(${p})">${p}</button>`);
    }
    if (winEnd < pages) btns.push(`${winEnd < pages - 1 ? '<span class="pg-dots">…</span>' : ''}<button type="button" class="pg-btn" onclick="goTaskPage(${pages})">${pages}</button>`);
    btns.push(`<button type="button" class="pg-btn" ${taskPage >= pages ? 'disabled' : ''} onclick="goTaskPage(${taskPage + 1})" aria-label="下一页">›</button>`);
    $('taskPagerBtns').innerHTML = btns.join('');
  }

  if (!allTasks.length){
    $('taskBody').innerHTML = '<tr><td colspan="8" class="empty">暂无任务记录</td></tr>';
    return;
  }
  if (!slice.length){
    $('taskBody').innerHTML = '<tr><td colspan="8" class="empty">没有符合筛选条件的任务</td></tr>';
    return;
  }

  $('taskBody').innerHTML = slice.map(item => {
    const norm = _normTaskStatus(item.status);
    const active = norm === 'queued' || norm === 'processing';
    const cls = norm === 'succeeded' ? 'ok' : norm === 'failed' ? 'bad'
              : norm === 'processing' ? 'info' : norm === 'cancelled' ? 'mute' : 'warn';
    const accountLabel = accounts.find(a => a.id === item.account)?.label;
    const accountText = accountLabel ? accountLabel + ' (' + item.account + ')' : item.account;
    const akObj = (item.api_key_id && typeof _apiKeys !== 'undefined' && Array.isArray(_apiKeys))
      ? _apiKeys.find(k => k.id === item.api_key_id) : null;
    const akBadge = item.api_key_id
      ? ` <span class="badge mute" title="API Key">${esc(akObj ? akObj.name : item.api_key_id)}</span>` : '';
    const batchBadge = item.batch_id
      ? ` <button type="button" class="badge info mono" style="margin-left:4px;cursor:pointer;border:0;padding:1px 6px" data-filter-batch="${esc(encodeURIComponent(String(item.batch_id)))}" title="点击按批次筛选">${esc(item.batch_id)}</button>` : '';
    let out = '—';
    const resBytes = item.result ? (item.result.bytes ?? item.result.size) : null;
    if (item.result && item.result.url){
      const rawUrl = String(item.result.url);
      const safeHref = ((rawUrl.startsWith('/') && !rawUrl.startsWith('//')) || /^https?:\/\//i.test(rawUrl)) ? rawUrl : '#';
      out = `<a class="task-res-link" href="${esc(safeHref)}" target="_blank" rel="noopener noreferrer">查看结果 ↗</a>${resBytes ? ` <span class="mono">${fmtBytes(resBytes)}</span>` : ''}`;
    } else if (item.error){
      out = `<span style="color:var(--bad)">${esc(String(item.error).slice(0,120))}</span>`;
    }
    const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
    const kindBadge = item.kind === 'video'
      ? '<span class="badge info">视频</span>'
      : '<span class="badge purple">图片</span>';
    return `<tr>
      <td class="mono"><b style="color:var(--text)">${esc(item.id)}</b>${akBadge}${batchBadge}${item.account ? `<br><small>${esc(accountText)} · #${item.attempt || 1}</small>` : ''}</td>
      <td>${kindBadge}</td>
      <td><span class="ellip" title="${esc(item.prompt)}">${esc(item.prompt)}</span></td>
      <td><span class="badge ${cls}">${esc(item.status)}</span></td>
      <td class="mono">${taskDuration(item)}</td>
      <td class="mono">${fmtTime(item.created_at)}</td>
      <td>${out}</td>
      <td style="white-space:nowrap">
        <button class="ghost mini" data-detail-task="${esc(encodeURIComponent(String(item.id)))}" title="详情" aria-label="详情">详情</button>
        <button class="ghost mini" data-reuse-task="${esc(encodeURIComponent(String(item.id)))}" title="复用提示词" aria-label="复用提示词">复用</button>
        ${(!isViewer && (norm === 'failed' || norm === 'cancelled')) ? `<button class="ghost mini" data-retry-task="${esc(encodeURIComponent(String(item.id)))}" title="重试任务" aria-label="重试任务">重试</button>` : ''}
        ${isViewer ? '' : (active ? `<button class="danger mini" data-cancel-task="${esc(encodeURIComponent(String(item.id)))}" title="取消任务" aria-label="取消任务">取消</button>` : `<button class="danger mini icon-btn" data-del-task="${esc(encodeURIComponent(String(item.id)))}" title="删除" aria-label="删除"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg></button>`)}
      </td>
    </tr>`;
  }).join('');
}

function openTaskDetail(tid){
  const item = allTasks.find(x => String(x.id) === tid);
  const dlg = $('taskDetailDialog');
  const body = $('taskDetailBody');
  if (!item || !dlg || !body) return;
  const accountLabel = accounts.find(a => a.id === item.account)?.label;
  const accountText = item.account ? (accountLabel ? `${accountLabel} (${item.account})` : item.account) : '—';
  const akObj = (item.api_key_id && typeof _apiKeys !== 'undefined' && Array.isArray(_apiKeys))
    ? _apiKeys.find(k => k.id === item.api_key_id) : null;
  const akText = item.api_key_id ? (akObj ? `${akObj.name} (${item.api_key_id})` : item.api_key_id) : '主密钥';
  const resUrl = item.result && item.result.url ? safeUrl(item.result.url) : '';
  const copyId = `task-prompt-${Math.random().toString(36).slice(2, 8)}`;
  body.innerHTML = `
    <div style="display:grid;grid-template-columns:110px 1fr;gap:8px 12px;font-size:13px;align-items:start">
      <div style="color:var(--muted)">任务 ID</div><div class="mono">${esc(item.id)}</div>
      ${item.batch_id ? `<div style="color:var(--muted)">批次 ID</div><div class="mono">${esc(item.batch_id)}</div>` : ''}
      <div style="color:var(--muted)">类型 / 状态</div><div>${esc(item.kind || '—')} · ${esc(item.status || '—')}</div>
      <div style="color:var(--muted)">账号 / 重试</div><div class="mono">${esc(accountText)} · #${esc(item.attempt || 1)}</div>
      <div style="color:var(--muted)">来源密钥</div><div class="mono">${esc(akText)}</div>
      <div style="color:var(--muted)">耗时</div><div class="mono">${taskDuration(item)}</div>
      <div style="color:var(--muted)">创建时间</div><div class="mono">${fmtTime(item.created_at)}</div>
      <div style="color:var(--muted)">提示词</div>
      <div>
        <pre id="${copyId}" class="out" style="white-space:pre-wrap;margin:0 0 6px">${esc(item.prompt || '')}</pre>
        <button type="button" class="ghost mini" data-copy-target="${copyId}">复制</button>
      </div>
      ${item.error ? `<div style="color:var(--muted)">错误信息</div><pre class="out" style="white-space:pre-wrap;margin:0;color:var(--bad)">${esc(item.error)}</pre>` : ''}
      ${resUrl ? `<div style="color:var(--muted)">结果</div><div><a class="task-res-link" href="${esc(resUrl)}" target="_blank" rel="noopener noreferrer">${esc(resUrl)} ↗</a>${(item.result.bytes ?? item.result.size) ? ` <span class="mono">${fmtBytes(item.result.bytes ?? item.result.size)}</span>` : ''}</div>` : ''}
    </div>`;
  const copyBtn = body.querySelector(`[data-copy-target="${copyId}"]`);
  if (copyBtn) copyBtn.addEventListener('click', () => copyText($(copyId)?.textContent || ''));
  if (!dlg.open) dlg.showModal();
}

function exportTasksJson(){
  const { list } = getFilteredTasks();
  if (!list.length) return toast('当前没有可导出的任务记录', 'warn');
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  const stamp = `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}`;
  const blob = new Blob([JSON.stringify(list, null, 2)], { type: 'application/json;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `muse2api-tasks-${stamp}.json`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 100);
  toast(`已导出 ${list.length} 条任务记录`, 'ok');
}

async function exportTasksCsv(){
  const st = $('taskStatusFilter')?.value || '';
  const kind = $('taskKindFilter')?.value || '';
  const qs = new URLSearchParams({format: 'csv'});
  if (st) qs.set('status', st);
  if (kind) qs.set('kind', kind);
  try{
    const headers = {};
    if (KEY) headers['Authorization'] = 'Bearer ' + KEY;
    const res = await fetch('/admin/tasks/export?' + qs.toString(), {headers});
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `muse2api-tasks-${Date.now()}.csv`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    toast('已导出服务端完整任务 CSV', 'ok');
  }catch(e){ toast('导出 CSV 失败：' + e.message, 'bad'); }
}

$('taskBody')?.addEventListener('click', (e) => {
  const batchBtn = e.target.closest('button[data-filter-batch]');
  if (batchBtn) {
    let bid = batchBtn.dataset.filterBatch || '';
    try { bid = decodeURIComponent(bid); } catch(_) {}
    if ($('taskSearch')) { $('taskSearch').value = bid; onTaskFilterChange(); }
    return;
  }
  const detailBtn = e.target.closest('button[data-detail-task]');
  if (detailBtn) {
    let tid = detailBtn.dataset.detailTask;
    try { tid = decodeURIComponent(tid); } catch(_) {}
    openTaskDetail(tid);
    return;
  }
  const reuseBtn = e.target.closest('button[data-reuse-task]');
  if (reuseBtn) {
    let tid = reuseBtn.dataset.reuseTask;
    try { tid = decodeURIComponent(tid); } catch(_) {}
    const task = allTasks.find(x => String(x.id) === tid);
    if (task) {
      const targetId = task.kind === 'video' ? 'vidPrompt' : 'imgPrompt';
      const el = $(targetId);
      if (el) {
        el.value = task.prompt || '';
        goTab('play');
        el.focus();
        toast('已填入接口测试页', 'ok');
      }
    }
    return;
  }
  const retryBtn = e.target.closest('button[data-retry-task]');
  if (retryBtn) {
    let tid = retryBtn.dataset.retryTask;
    try { tid = decodeURIComponent(tid); } catch(_) {}
    retryTask(tid);
    return;
  }
  const cancelBtn = e.target.closest('button[data-cancel-task]');
  if (cancelBtn) {
    let tid = cancelBtn.dataset.cancelTask;
    try { tid = decodeURIComponent(tid); } catch(_) {}
    cancelTask(tid);
    return;
  }
  const btn = e.target.closest('button[data-del-task]');
  if (!btn) return;
  try { delTask(decodeURIComponent(btn.dataset.delTask)); }
  catch(_) { delTask(btn.dataset.delTask); }
});

function onTaskFilterChange(){ taskPage = 1; renderTasks(); }
function resetTaskFilters(){
  if ($('taskSearch')) $('taskSearch').value = '';
  if ($('taskStatusFilter')) $('taskStatusFilter').value = '';
  if ($('taskKindFilter')) $('taskKindFilter').value = '';
  if ($('taskDateFrom')) $('taskDateFrom').value = '';
  if ($('taskDateTo')) $('taskDateTo').value = '';
  taskPage = 1;
  renderTasks();
}
function toggleTaskSort(){ taskSortDesc = !taskSortDesc; taskPage = 1; renderTasks(); }
function goTaskPage(p){ taskPage = Math.max(1, p); renderTasks(); }
function onTaskPageSizeChange(){
  taskPageSize = Number($('taskPageSize')?.value) || 20;
  taskPage = 1;
  renderTasks();
}

function renderTaskHistoryScope(){
  const truncated = taskHistoryTotal > allTasks.length;
  if ($('btnLoadMoreTasks')) $('btnLoadMoreTasks').hidden = !truncated || taskHistoryLimit >= MAX_TASK_HISTORY;
  if ($('taskHistoryScope')) {
    $('taskHistoryScope').hidden = !truncated;
    $('taskHistoryScope').textContent = LANG === 'en'
      ? `Loaded ${allTasks.length} of ${taskHistoryTotal} records. Search and export use loaded records.`
      : `已加载 ${allTasks.length} / ${taskHistoryTotal} 条记录，搜索和导出仅包含已加载记录。`;
  }
}
function loadMoreTasks(){
  return loadTasks(Math.min(taskHistoryLimit * 2, MAX_TASK_HISTORY));
}
async function loadLiveQueue(){
  const card = $('liveQueueCard');
  if (!card) return;
  try{
    const d = await api('/admin/queue/live');
    renderLiveQueue(d);
  }catch(_e){
    // Ignore on mock fixtures or before auth.
  }
}

function renderLiveQueue(d){
  const card = $('liveQueueCard');
  const badges = $('liveQueueBadges');
  const body = $('liveQueueBody');
  if (!card || !body || !d || typeof d !== 'object') return;
  const isEn = LANG === 'en';
  const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
  const conc = d.concurrency || {};
  const vq = d.video_queue || {};
  if (badges) {
    const busyList = Array.isArray(d.busy_accounts) ? d.busy_accounts : [];
    const parts = [
      `<span class="badge info">${isEn ? 'Concurrency' : '并发'}: ${esc(conc.in_use || 0)} / ${esc(conc.limit || 2)}</span>`,
      `<span class="badge ${(vq.active || 0) >= (vq.limit || 16) ? 'warn' : 'mute'}">${isEn ? 'Video queue' : '视频队列'}: ${esc(vq.active || 0)} / ${esc(vq.limit || 16)}</span>`,
    ];
    for (const ba of busyList.slice(0, 6)) {
      parts.push(`<span class="badge ok">${esc(ba.label || ba.id)}</span>`);
    }
    badges.innerHTML = parts.join('');
  }
  const running = Array.isArray(d.running) ? d.running : [];
  const queued = Array.isArray(d.queued) ? d.queued : [];
  if (!running.length && !queued.length) {
    body.textContent = isEn ? 'No running or queued tasks right now' : '当前无运行中或排队中的任务';
    card.style.display = '';
    return;
  }
  const rows = [];
  for (const t of running) {
    const accTxt = t.account_label ? ` · ${esc(t.account_label)}` : '';
    const cancelBtn = isViewer ? '' : ` <button type="button" class="danger mini" onclick="cancelTask(decodeURIComponent('${encodeURIComponent(String(t.id || ''))}'))">${isEn ? 'Cancel' : '取消'}</button>`;
    rows.push(`<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:5px 0;border-bottom:1px dashed var(--line);flex-wrap:wrap">` +
      `<span><span class="badge info">${isEn ? 'Running' : '执行中'}</span> <code class="mono">${esc(t.id || '')}</code> <span class="badge mute">${esc(t.kind || '')}</span>${accTxt} · ${esc(t.prompt || '')}</span>` +
      `<span><span class="mono" style="color:var(--muted)">${esc(t.elapsed_sec || 0)}s</span>${cancelBtn}</span></div>`);
  }
  for (const t of queued) {
    const cancelBtn = isViewer ? '' : ` <button type="button" class="danger mini" onclick="cancelTask(decodeURIComponent('${encodeURIComponent(String(t.id || ''))}'))">${isEn ? 'Cancel' : '取消'}</button>`;
    rows.push(`<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:5px 0;border-bottom:1px dashed var(--line);flex-wrap:wrap">` +
      `<span><span class="badge warn">#${esc(t.position || 0)} ${isEn ? 'Queued' : '排队中'}</span> <code class="mono">${esc(t.id || '')}</code> <span class="badge mute">${esc(t.kind || '')}</span> · ${esc(t.prompt || '')}</span>` +
      `<span><span class="mono" style="color:var(--muted)">${esc(t.wait_sec || 0)}s</span>${cancelBtn}</span></div>`);
  }
  body.innerHTML = rows.join('');
  card.style.display = '';
}

async function loadTasks(limit = taskHistoryLimit){
  const seq = ++taskLoadSequence;
  const more = $('btnLoadMoreTasks');
  more.disabled = true;
  try{
    const d = await api('/admin/tasks?limit=' + limit);
    if (seq !== taskLoadSequence) return;
    taskHistoryLimit = limit;
    allTasks = d.tasks || [];
    taskHistoryTotal = typeof d.total === 'number' ? d.total : allTasks.length;
    $('taskCount').textContent = taskHistoryTotal > allTasks.length
      ? `${allTasks.length} / ${taskHistoryTotal}`
      : allTasks.length;
    updateTaskStats(allTasks);
    renderTasks();
    renderTaskHistoryScope();
    loadLiveQueue();
  }catch(e){
    if (seq !== taskLoadSequence) return;
    if (allTasks.length) toast((LANG === 'en' ? 'Could not load tasks: ' : '加载任务失败：') + e.message, 'bad');
    else $('taskBody').innerHTML = `<tr><td colspan="8" class="empty">${LANG === 'en' ? 'Could not load tasks: ' : '加载任务失败：'}${esc(e.message)}</td></tr>`;
  }finally{
    if (seq === taskLoadSequence) more.disabled = false;
  }
}
async function retryTask(id){
  try{
    const r = await api('/admin/tasks/' + encodeURIComponent(id) + '/retry', {method:'POST'});
    toast(`已重新提交新任务：${r.new_task_id || ''}`, 'ok');
    loadTasks();
  }catch(e){ toast('重试失败：' + e.message, 'bad'); }
}
async function cancelTask(id){
  if (!confirm(LANG === 'en' ? `Cancel active task ${id}?` : `确定取消正在排队/处理中的任务 ${id}？`)) return;
  try{
    await api('/admin/tasks/' + encodeURIComponent(id) + '/cancel', {method:'POST'});
    toast(LANG === 'en' ? 'Task cancelled' : '已发送取消信号并标记为 cancelled', 'ok');
    loadTasks();
  }catch(e){ toast('取消失败：' + e.message, 'bad'); }
}
async function delTask(id){
  try{ await api('/admin/tasks/' + encodeURIComponent(id), {method:'DELETE'}); loadTasks(); }
  catch(e){ toast('删除失败：' + e.message, 'bad'); }
}
async function retryFailedTasks(){
  if (!confirm(LANG === 'en' ? 'Retry up to 10 recent failed/cancelled tasks?' : '确定批量重试最近最多 10 条失败或已取消的任务？')) return;
  try{
    const r = await api('/admin/tasks/retry-failed', {method:'POST', body: JSON.stringify({limit: 10})});
    toast(LANG === 'en'
      ? `Retried ${r.retried || 0} task(s), skipped ${r.skipped || 0}`
      : `已批量重试 ${r.retried || 0} 条任务，跳过 ${r.skipped || 0} 条`, 'ok');
    loadTasks();
  }catch(e){ toast('批量重试失败：' + e.message, 'bad'); }
}
async function clearFailedTasks(){
  if (!confirm(LANG === 'en' ? 'Remove all failed task records?' : '确定清理所有失败的任务记录？（排队、处理中及已完成记录会保留）')) return;
  try{
    const r = await api('/admin/tasks/clear', {method:'POST', body: JSON.stringify({only_failed: true})});
    toast(LANG === 'en' ? `Removed ${r.removed} failed record(s)` : `已清理 ${r.removed} 条失败记录`, 'ok');
    loadTasks();
  }catch(e){ toast('清理失败：' + e.message, 'bad'); }
}
async function clearTasks(){
  if (!confirm(LANG === 'en' ? 'Clear finished task records? Active tasks and generated media will be kept.' : '确定清理已结束的任务记录？排队、处理中任务和已生成的媒体文件会保留。')) return;
  try{
    const r = await api('/admin/tasks/clear', {method:'POST', body: JSON.stringify({keep: 0})});
    toast(`已清空 ${r.removed} 条记录`, 'ok'); loadTasks();
  }catch(e){ toast('清空失败：' + e.message, 'bad'); }
}
