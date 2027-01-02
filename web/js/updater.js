/* ================= 官方仓库实时更新检测、弹窗通知与一键升级 ================= */
let _notifiedSha = _lsGet('muse2api_notified_sha') || '';
let _dismissedSha = _lsGet('muse2api_dismissed_sha') || '';
let _lastRepoStatus = null;

function toggleRepoPanel(){
  const el = $('repoPanel');
  if (!el) return;
  const show = el.style.display === 'none';
  el.style.display = show ? 'block' : 'none';
  if (show) loadRepoStatus(false);
}

function dismissUpdateBanner(){
  if (_lastRepoStatus && _lastRepoStatus.remote_sha){
    _dismissedSha = _lastRepoStatus.remote_sha;
    _lsSet('muse2api_dismissed_sha', _dismissedSha);
  }
  $('updateBanner').classList.remove('show');
  $('btnRepoTop').classList.remove('updpill-alert');
  if (_lastRepoStatus?.local_version) $('repoTopTxt').textContent = 'v' + _lastRepoStatus.local_version;
}

let _statusSeq = 0;
let _statusInFlightGen = null;
let _adminEventForbiddenKey = null;
let _repoInFlight = false;
let _repoSeq = 0;

async function loadRepoStatus(force){
  if (_repoInFlight && !force) return;
  const seq = ++_repoSeq;
  _repoInFlight = true;
  try{
    let s = await api('/admin/update/check' + (force ? '?force=true' : ''));
    if (seq !== _repoSeq) return;
    _lastRepoStatus = s;
    const repoUrl = /^https?:\/\//i.test(s.repo_url || '') ? String(s.repo_url) : '';
    for (const id of ['repoHomeLink','repoPanelLink','repoFooterLink']) {
      const link=$(id); if(link && repoUrl){link.href=repoUrl;link.title=repoUrl;}
    }
    if($('repoPanelLink')) $('repoPanelLink').textContent=(repoUrl ? repoUrl.replace('https://github.com/','') : 'repository')+' ↗';
    if($('repoCommitsLink') && repoUrl) $('repoCommitsLink').href=repoUrl+'/commits/'+encodeURIComponent(s.repo_ref||'main');
    const badge = $('repoBadge');
    const topBtn = $('btnRepoTop');
    const desc = $('repoStatusDesc');
    const box = $('repoCommitsBox');
    const banner = $('updateBanner');
    const lVer = 'v' + (s.local_version || 'unknown');
    const rVer = s.remote_version ? ('v' + s.remote_version) : (s.remote_sha ? ('@' + s.remote_sha) : 'unknown');

    // Managed images may intentionally pin an earlier commit of the same release.
    const sameRelease = s.managed_deployment && s.has_update && !s.check_error &&
      s.local_sha && s.remote_sha && s.local_version && s.local_version === s.remote_version;
    const notify = s.has_update && !sameRelease && s.remote_sha !== _dismissedSha;
    const state = sameRelease
      ? (LANG === 'en' ? 'Same version, different commit' : '同版本，提交不同')
      : LANG === 'en'
        ? (s.has_update ? 'Update available' : s.up_to_date === true ? 'Up to date' : 'Version status unconfirmed')
        : (s.has_update ? '有更新' : s.up_to_date === true ? '已是最新' : '版本状态待确认');
    badge.className = 'badge ' + (notify ? 'warn' : s.up_to_date === true ? 'ok' : 'mute');
    badge.textContent = `${state} · ${lVer} (${s.local_sha || 'unknown'})`;
    topBtn.classList.toggle('updpill-alert', !!notify);
    topBtn.innerHTML = `📦 <span id="repoTopTxt">${esc(lVer)}${s.has_update && !notify ? '' : ' · ' + esc(state)}</span>`;
    const bannerHighlights = LANG === 'en' ? (s.highlights_en || s.highlights) : s.highlights;
    $('updBannerVer').textContent = rVer + ' (' + (s.remote_sha || 'unknown') + ')';
    $('updBannerMsg').textContent = s.managed_deployment
      ? (LANG === 'en' ? 'Rebuild and switch the configured image to update.' : '请从配置的仓库分支重建并切换镜像。')
      : ((bannerHighlights || [])[0] || s.remote_msg || state);
    banner.classList.toggle('show', !!notify && !!s.remote_sha);
    desc.innerHTML = `${LANG === 'en' ? 'Installed version: ' : '当前已部署版本：'}<code>${esc(lVer)}</code>（Commit: <code>${esc(s.local_sha || '—')}</code>） · ` +
      `${LANG === 'en' ? 'Update source: ' : '更新来源：'}<a href="${esc(repoUrl || '#')}" target="_blank" rel="noopener noreferrer">${esc(repoUrl || '—')}</a> / <code>${esc(s.repo_ref || 'main')}</code><br>` +
      `${LANG === 'en' ? 'Remote version: ' : '远端版本：'}<code>${esc(s.remote_version || '未知')}</code>（Commit: <code>${esc(s.remote_sha || '—')}</code>）` +
      (s.check_error ? `<br>${esc(s.check_error)}` : '') +
      (s.managed_deployment ? '<br>此实例通过镜像部署，更新需从上述分支构建并切换容器。' : '');
    for (const id of ['btnRepoPull', 'btnBannerUpgrade']) {
      const btn = $(id); if (btn) btn.disabled = !!s.managed_deployment;
    }

    let html = '';
    const highlights = (LANG === 'en' && Array.isArray(s.highlights_en) && s.highlights_en.length) ? s.highlights_en : s.highlights;
    if (Array.isArray(highlights) && highlights.length){
      html += `<div style="margin-bottom:8px"><b style="color:var(--text)">✨ 当前版本核心特性 (${esc(rVer)})：</b><ul style="margin:4px 0 0 18px;padding:0;color:var(--muted)">` +
        highlights.map(h => `<li>${esc(h)}</li>`).join('') + `</ul></div>`;
    }
    if (Array.isArray(s.recent_commits) && s.recent_commits.length){
      html += `<div><b style="color:var(--text)">📜 官方仓库最近提交动态：</b><div style="margin-top:5px;display:flex;flex-direction:column;gap:4px">` +
        s.recent_commits.slice(0, 5).map(c => {
          const safeUrl = /^https?:\/\//i.test(c.url || '') ? c.url : (repoUrl || '#');
          return `<div style="display:flex;gap:8px;align-items:center"><a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="mono" style="color:var(--accent)">[${esc(c.sha)}]</a><span>${esc(c.message)}</span><span class="mono" style="margin-left:auto">${esc((c.date||'').replace('T',' ').replace('Z',''))}</span></div>`;
        }
        ).join('') + `</div></div>`;
    }
    if (box) box.innerHTML = html || '<span style="color:var(--muted)">暂无提交记录</span>';
    if (force) toast(state, sameRelease ? '' : s.up_to_date === true ? 'ok' : 'warn');
  }catch(e){
    if (seq !== _repoSeq) return;
    if ($('repoBadge')) { $('repoBadge').className = 'badge mute'; $('repoBadge').textContent = '待鉴权'; }
  }finally{
    if (seq === _repoSeq) _repoInFlight = false;
  }
}

async function upgradeNow(){
  if (_lastRepoStatus?.managed_deployment) return toast('此实例通过镜像部署，请从配置的仓库分支更新容器', 'warn');
  const upgradePrompt = (LANG === 'en' ? 'Update and restart from ' : '确定从 ')
    + (_lastRepoStatus?.repo_url || '') + ' / ' + (_lastRepoStatus?.repo_ref || 'main')
    + (LANG === 'en' ? '?' : ' 更新并重启服务吗？');
  if (!confirm(upgradePrompt)) return;
  const btn1 = $('btnRepoPull'), btn2 = $('btnBannerUpgrade');
  if (btn1) { btn1.disabled = true; btn1.innerHTML = '<span class="spin"></span>正在在线更新…'; }
  if (btn2) { btn2.disabled = true; btn2.innerHTML = '<span class="spin"></span>正在在线更新…'; }
  try{
    const r = await api('/admin/update/upgrade', {method: 'POST', body: JSON.stringify({restart: true})});
    toast('✓ ' + (r.message || '更新完成') + '，服务正在重启，就绪后将自动刷新页面…', 'ok');
    $('updateBanner').classList.remove('show');
    let tries = 0;
    const waitReady = async () => {
      tries++;
      try{
        const hr = await fetch('/healthz?t=' + Date.now(), {cache: 'no-store'});
        if (hr.ok) { location.reload(); return; }
      }catch(_){}
      if (tries < 20) setTimeout(waitReady, 1000);
      else location.reload();
    };
    setTimeout(waitReady, 2500);
  }catch(e){
    toast('在线更新失败：' + e.message, 'bad');
    if (btn1) { btn1.disabled = false; btn1.textContent = '⚡ 一键从 GitHub 在线更新并重启'; }
    if (btn2) { btn2.disabled = false; btn2.textContent = '⚡ 一键在线升级并重启'; }
  }
}

let generationQueueLoaded = false;
function renderGenerationQueue(settings, config, concurrency) {
  if (!settings || !config) return;
  const effLimit = (concurrency && concurrency.limit) || settings.max_concurrency || 2;
  const inUse = (concurrency && concurrency.in_use) || 0;
  if (!generationQueueLoaded) {
    $('generationQueueTimeout').value = settings.queue_timeout;
    if ($('generationMaxConcurrency')) $('generationMaxConcurrency').value = settings.max_concurrency ?? effLimit;
    generationQueueLoaded = true;
  }
  $('generationQueueSummary').textContent = LANG === 'en'
    ? `Active concurrency: ${inUse} / ${effLimit} · Execution budget: video ${config.video_timeout}s · image ${config.image_timeout}s`
    : `当前并发：${inUse} / ${effLimit} · 实际生成时限：视频 ${config.video_timeout} 秒 · 图片 ${config.image_timeout} 秒`;
}
function fillConcurrencyByAccounts() {
  const inp = $('generationMaxConcurrency');
  if (!inp) return;
  const list = (typeof accounts !== 'undefined' && Array.isArray(accounts)) ? accounts : [];
  const now = Math.floor(Date.now() / 1000);
  const ready = list.filter(a => a.enabled && a.ok !== false && (a.cookie_count || 0) > 0 && !(a.expires_at && a.expires_at <= now)).length;
  const val = Math.max(1, Math.min(32, ready || 2));
  inp.value = val;
  toast(LANG === 'en' ? `Filled concurrency: ${val} (save to apply)` : `已按可用账号数填入并发：${val}（点击保存立即生效）`, 'ok');
}
async function saveGenerationQueue() {
  if (!$('generationQueueForm').reportValidity()) return;
  const button=$('generationQueueSave');button.disabled=true;
  const payload = {queue_timeout:Number($('generationQueueTimeout').value)};
  if ($('generationMaxConcurrency')) payload.max_concurrency = Number($('generationMaxConcurrency').value);
  try {
    await api('/admin/generation-queue',{method:'PUT',body:JSON.stringify(payload)});
    generationQueueLoaded=false;
    await loadStatus();
    if (typeof loadPoolCapacity === 'function') loadPoolCapacity();
    toast('并发与排队设置已保存（已立即生效）','ok');
  }
  catch(e){toast(e.message,'bad');}finally{button.disabled=false;}
}
let _modelAliases = {};
let _modelAliasesLoaded = false;

async function loadModelAliases(){
  const box = $('modelAliasesList');
  if (!box) return;
  try{
    const d = await api('/admin/model-aliases');
    _modelAliases = (d && d.aliases && typeof d.aliases === 'object') ? {...d.aliases} : {};
    _modelAliasesLoaded = true;
    renderModelAliases();
  }catch(_e){
    // Ignore before auth or on mock servers.
  }
}

function renderModelAliases(){
  const box = $('modelAliasesList');
  if (!box) return;
  const keys = Object.keys(_modelAliases).sort();
  if (!keys.length) {
    box.textContent = LANG === 'en' ? 'No custom aliases yet' : '暂无自定义别名';
    return;
  }
  const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
  box.innerHTML = keys.map(k => {
    const rmBtn = isViewer ? '' : ` <button type="button" class="ghost mini" onclick="removeModelAliasRow(decodeURIComponent('${encodeURIComponent(k)}'))">×</button>`;
    return `<span class="badge info" style="margin:2px 6px 2px 0"><code class="mono">${esc(k)}</code> → <code class="mono">${esc(_modelAliases[k])}</code>${rmBtn}</span>`;
  }).join('');
}

function addModelAliasRow(){
  const aliasInp = $('maNewAlias');
  const tgtSel = $('maNewTarget');
  if (!aliasInp || !tgtSel) return;
  const k = aliasInp.value.trim().toLowerCase();
  const v = tgtSel.value.trim().toLowerCase();
  if (!k) { toast('请输入自定义模型名', 'warn'); return; }
  if (!/^[a-z0-9][a-z0-9._:/-]{0,79}$/.test(k)) { toast('模型别名格式无效（仅支持小写字母、数字及 . _ : / -）', 'warn'); return; }
  if (['muse-spark', 'muse-image', 'muse-image-2.0', 'muse-video', 'muse-video-2.0'].includes(k)) {
    toast('不能覆盖内置标准模型 ID', 'warn'); return;
  }
  _modelAliases[k] = v;
  aliasInp.value = '';
  renderModelAliases();
}

function removeModelAliasRow(alias){
  delete _modelAliases[alias];
  renderModelAliases();
}

async function saveModelAliases(){
  try{
    const r = await api('/admin/model-aliases', {method: 'PUT', body: JSON.stringify({aliases: _modelAliases})});
    _modelAliases = (r && r.aliases && typeof r.aliases === 'object') ? {...r.aliases} : {};
    renderModelAliases();
    toast('自定义模型别名已保存（已立即生效）', 'ok');
  }catch(e){
    toast('保存别名失败：' + e.message, 'bad');
  }
}

function taskDuration(task) {
  if (task.total_elapsed == null && task.queue_elapsed == null) return task.elapsed ? `${task.elapsed}s` : '—';
  const total = task.total_elapsed ?? Math.max(0, Date.now()/1000 - task.created_at);
  const queue = task.status === 'queued' ? total : task.queue_elapsed || 0;
  const generation = task.elapsed ?? (task.status === 'processing' ? Math.max(0, total - queue) : 0);
  return `${LANG === 'en' ? 'Queue' : '排队'} ${queue.toFixed(1)}s<br>${LANG === 'en' ? 'Generate' : '生成'} ${generation.toFixed(1)}s<br>${LANG === 'en' ? 'Total' : '总计'} ${total.toFixed(1)}s`;
}


function onWebhookFormatChange(){
  const fmt = $('whFormat')?.value || 'generic';
  if ($('whChatIdWrap')) $('whChatIdWrap').style.display = fmt === 'telegram' ? '' : 'none';
}

async function loadWebhook(){
  if (!$('webhookPanel')) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const d = await api('/admin/webhook');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if ($('whEnabled')) $('whEnabled').checked = !!d.enabled;
    if ($('whFormat')) $('whFormat').value = d.format || 'generic';
    if ($('whUrl')) $('whUrl').value = d.url || '';
    if ($('whChatId')) $('whChatId').value = d.telegram_chat_id || '';
    if ($('whSecret')) $('whSecret').value = '';
    if ($('whSecretStatus')) $('whSecretStatus').textContent = d.has_secret ? '已配置签名密钥' : '';
    if ($('whQuietEnabled')) $('whQuietEnabled').checked = !!d.quiet_hours_enabled;
    if ($('whQuietStart')) $('whQuietStart').value = d.quiet_start || '23:00';
    if ($('whQuietEnd')) $('whQuietEnd').value = d.quiet_end || '08:00';
    if ($('whQuietAllowCrit')) $('whQuietAllowCrit').checked = d.quiet_allow_critical !== false;
    const evSet = new Set(d.events || ['task_completed', 'task_failed', 'account_error']);
    document.querySelectorAll('input[name="whEvent"]').forEach(cb => { cb.checked = evSet.has(cb.value); });
    onWebhookFormatChange();
    loadWebhookDeliveries();
  }catch(_){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if ($('whEnabled')) $('whEnabled').checked = false;
    if ($('whQuietEnabled')) $('whQuietEnabled').checked = false;
    if ($('whUrl')) $('whUrl').value = '';
    if ($('whChatId')) $('whChatId').value = '';
    if ($('whSecret')) $('whSecret').value = '';
    if ($('whSecretStatus')) $('whSecretStatus').textContent = '';
  }
}

async function loadWebhookDeliveries(){
  const body = $('whDeliveriesBody');
  if (!body) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const d = await api('/admin/webhook/deliveries?limit=20');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const rows = d.deliveries || [];
    if (!rows.length){
      body.innerHTML = '<tr><td colspan="7" class="empty">暂无投递记录</td></tr>';
      return;
    }
    const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
    body.innerHTML = rows.map(r => {
      const act = (r.replayable && r.id && !isViewer)
        ? `<button type="button" class="ghost mini admin-only" data-wh-replay="${esc(r.id)}">重放</button>`
        : '<span style="color:var(--muted)">—</span>';
      return `<tr><td class="mono">${fmtTime(r.ts)}</td><td class="mono">${esc(r.event)}</td><td class="mono">${esc(r.target_host || '—')}</td>` +
        `<td><span class="badge ${r.ok ? 'ok' : 'bad'} mono">${r.ok ? 'OK' : 'FAIL'} ${r.status_code || ''}</span></td>` +
        `<td class="mono">${r.latency_ms || 0}ms</td><td class="mono">${esc(r.error || '—')}</td><td>${act}</td></tr>`;
    }).join('');
  }catch(_){}
}

$('whDeliveriesBody')?.addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-wh-replay]');
  if (!btn || btn.disabled) return;
  const did = btn.dataset.whReplay || '';
  if (!did) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  btn.disabled = true;
  try{
    const r = await api('/admin/webhook/deliveries/' + encodeURIComponent(did) + '/replay', {method: 'POST'});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast(`✓ 重放成功 (HTTP ${r.status_code || 200})`, 'ok');
    loadWebhookDeliveries();
  }catch(err){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast('重放失败：' + err.message, 'bad');
    loadWebhookDeliveries();
  }finally{
    btn.disabled = false;
  }
});

async function clearWebhookDeliveries(){
  if (!confirm('确定清空 Webhook 投递历史？')) return;
  try{
    const r = await api('/admin/webhook/deliveries/clear', {method:'POST'});
    toast(`已清空 ${r.cleared || 0} 条投递记录`, 'ok');
    loadWebhookDeliveries();
  }catch(e){ toast('清空失败：' + e.message, 'bad'); }
}

async function saveWebhook(){
  const btn = $('btnSaveWebhook');
  if (btn) btn.disabled = true;
  const payload = {
    enabled: !!$('whEnabled')?.checked,
    format: $('whFormat')?.value || 'generic',
    url: ($('whUrl')?.value || '').trim(),
    telegram_chat_id: ($('whChatId')?.value || '').trim(),
    events: Array.from(document.querySelectorAll('input[name="whEvent"]:checked')).map(cb => cb.value),
    quiet_hours_enabled: !!$('whQuietEnabled')?.checked,
    quiet_start: ($('whQuietStart')?.value || '23:00').trim(),
    quiet_end: ($('whQuietEnd')?.value || '08:00').trim(),
    quiet_allow_critical: !!$('whQuietAllowCrit')?.checked,
  };
  const secretVal = ($('whSecret')?.value || '').trim();
  if (secretVal) payload.secret = secretVal;
  try{
    await api('/admin/webhook', {method: 'PUT', body: JSON.stringify(payload)});
    toast('Webhook 通知设置已保存', 'ok');
    loadWebhook();
  }catch(e){
    toast('保存失败：' + e.message, 'bad');
  }finally{
    if (btn) btn.disabled = false;
  }
}

async function testWebhook(){
  const btn = $('btnTestWebhook');
  if (btn) btn.disabled = true;
  try{
    const r = await api('/admin/webhook/test', {method: 'POST'});
    toast(`✓ 测试通知发送成功 (HTTP ${r.status_code || 200})`, 'ok');
    loadWebhookDeliveries();
  }catch(e){
    toast('测试通知失败：' + e.message, 'bad');
    loadWebhookDeliveries();
  }finally{
    if (btn) btn.disabled = false;
  }
}

let _lastAuditEvents = [];
let _lastServerLogs = [];

async function loadAuditLog(){
  const body = $('auditBody');
  if (!body) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const cat = $('auditCategoryFilter')?.value || '';
    const qs = cat ? `?limit=100&category=${encodeURIComponent(cat)}` : '?limit=100';
    const d = await api('/admin/audit' + qs);
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const events = d.events || [];
    _lastAuditEvents = events;
    if ($('auditCount')) $('auditCount').textContent = d.total ?? events.length;
    if (!events.length){
      body.innerHTML = '<tr><td colspan="4" class="empty">暂无审计记录</td></tr>';
      return;
    }
    const clsFor = ev => {
      if (/rate_limited|deleted/.test(ev)) return 'bad';
      if (/rotated|updated|created|reset_usage/.test(ev)) return 'info';
      return 'ok';
    };
    body.innerHTML = events.map(ev =>
      `<tr><td class="mono">${fmtTime(ev.ts)}</td>` +
      `<td><span class="badge ${clsFor(ev.event || '')} mono">${esc(ev.event)}</span></td>` +
      `<td class="mono">${esc(ev.target || '—')}</td>` +
      `<td>${esc(ev.detail || '—')}</td></tr>`
    ).join('');
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    body.innerHTML = `<tr><td colspan="4" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

function exportAuditLog(){
  if (!_lastAuditEvents.length) return toast('暂无审计记录', 'warn');
  const blob = new Blob([JSON.stringify(_lastAuditEvents, null, 2)], {type: 'application/json;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `muse2api-audit-${Date.now()}.json`;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 100);
}

async function loadServerLogs(){
  const box = $('serverLogBox');
  if (!box) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const lvl = $('logLevelFilter')?.value || 'ALL';
    const q = ($('logSearch')?.value || '').trim();
    const params = new URLSearchParams({limit: '150'});
    if (lvl && lvl !== 'ALL') params.set('level', lvl);
    if (q) params.set('q', q);
    const d = await api('/admin/logs?' + params.toString());
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const logs = d.logs || [];
    _lastServerLogs = logs;
    if ($('serverLogCount')) $('serverLogCount').textContent = d.total ?? logs.length;
    if (!logs.length){
      box.textContent = '暂无符合条件的运行日志';
      return;
    }
    box.textContent = logs.map(l => `[${fmtTime(l.ts)}] [${l.level}] ${l.message}`).join('\n');
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    box.textContent = `加载失败：${e.message}`;
  }
}

function copyServerLogs(){
  if (!_lastServerLogs.length) return toast('暂无运行日志', 'warn');
  const text = _lastServerLogs.map(l => `[${fmtTime(l.ts)}] [${l.level}] ${l.message}`).join('\n');
  copyText(text);
}

async function copyDiagnostics(){
  const btn = $('btnCopyDiag');
  if (btn) btn.disabled = true;
  try{
    const d = await api('/admin/diagnostics');
    await copyText(JSON.stringify(d, null, 2));
  }catch(e){
    toast('读取诊断报告失败：' + e.message, 'bad');
  }finally{
    if (btn) btn.disabled = false;
  }
}

async function downloadDiagnostics(){
  try{
    const headers = {};
    if (KEY) headers['Authorization'] = 'Bearer ' + KEY;
    const res = await fetch('/admin/diagnostics?download=1', {headers});
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `muse2api-diagnostics-${Date.now()}.json`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    toast('诊断快照已下载', 'ok');
  }catch(e){ toast('下载失败：' + e.message, 'bad'); }
}

async function runStorageCleanup(){
  const btn = $('btnStorageCleanup');
  const mediaOption = $('storageCleanupIncludeMedia');
  if (btn.disabled) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  const query = '?include_media=' + mediaOption.checked;
  btn.disabled = mediaOption.disabled = true;
  const en = LANG === 'en';
  try{
    const p = await api('/admin/storage/cleanup/preview' + query);
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const { eligible_temp: temp, eligible_media: media, eligible_thumbs: thumbs } = p;
    if (p.failures) {
      toast(en ? 'Storage scan was incomplete; no cleanup was run.' : '存储扫描不完整，未执行清理。', 'warn');
      return;
    }
    if (!(temp || media || thumbs)) {
      toast(en ? 'No eligible storage items to clean.' : '没有符合条件的清理项。', 'ok');
      return;
    }
    const summary = en
      ? 'Expired downloads: ' + temp + '\nExpired originals: ' + media + '\nOrphaned thumbnails: ' + thumbs + (p.protected_favorites ? '\nProtected favorites: ' + p.protected_favorites : '')
      : '超期临时下载：' + temp + ' 项\n超期媒体原件：' + media + ' 项\n孤立缩略图：' + thumbs + ' 项' + (p.protected_favorites ? '\n已保护收藏原件：' + p.protected_favorites + ' 项' : '');
    const scope = p.include_media && p.media_retention_days > 0
      ? (en ? 'Originals older than ' + p.media_retention_days + ' days may be permanently deleted.'
            : '超过 ' + p.media_retention_days + ' 天的媒体原件可能被永久删除。')
      : (en ? 'Media originals will not be deleted.' : '不会删除媒体原件。');
    if (!confirm(summary + '\n\n' + scope + (en ? '\nRun cleanup now?' : '\n现在执行清理？'))) return;
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const r = await api('/admin/storage/cleanup' + query, {method: 'POST'});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const done = en
      ? 'Removed: ' + r.removed_temp + ' downloads, ' + r.removed_media + ' originals, ' + r.removed_thumbs + ' orphaned previews.'
      : '已清理：临时下载 ' + r.removed_temp + ' 项，媒体原件 ' + r.removed_media + ' 项，孤立缩略图 ' + r.removed_thumbs + ' 项。';
    toast(done + (r.failures ? (en ? ' Failures: ' : ' 失败：') + r.failures : ''), r.failures ? 'warn' : 'ok');
    loadStatus();
    if (typeof loadMedia === 'function') loadMedia();
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast((en ? 'Storage cleanup failed: ' : '清理失败：') + e.message, 'bad');
  }finally{
    btn.disabled = mediaOption.disabled = false;
  }
}
function fmtUptime(sec){
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h ${m}m`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m ${s % 60}s`;
}

/* ================= 总览刷新 ================= */
async function loadStatus(force = false){
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  if (!force && _statusInFlightGen === myGen) return;
  const mySeq = ++_statusSeq;
  _statusInFlightGen = myGen;
  try{
    const d = await api('/admin/status');
    if (mySeq !== _statusSeq || (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen)) return;
    renderGenerationQueue(d.generation_queue, d.config, d.concurrency);
    if (typeof loadModelAliases === 'function') loadModelAliases();
    $('pSvc').className = 'pill on';
    $('pSvc').innerHTML = '<span class="led"></span>服务 <b>正常</b>';
    $('pBr').className = 'pill ' + (d.browser_running ? 'on' : 'off');
    $('pBr').innerHTML = `<span class="led"></span>浏览器 <b>${d.browser_running ? '运行中' : '空闲'}</b>`;
    const prevRole = typeof currentRole !== 'undefined' ? currentRole : 'admin';
    const nextRole = d.role === 'viewer' ? 'viewer' : 'admin';
    if (typeof currentRole !== 'undefined') currentRole = nextRole;
    if (typeof _lsSet === 'function') _lsSet('muse2api_role', nextRole);
    if (nextRole === 'viewer' && prevRole !== 'viewer') {
      if (typeof _lsRemove === 'function') {
        _lsRemove('muse2api_canvas_bridge');
        _lsRemove('muse2api_canvas_synced_fp');
      }
      if (typeof clearMuse2apiFromCanvasIdb === 'function') clearMuse2apiFromCanvasIdb();
    }
    if ($('roleViewerPill')) $('roleViewerPill').style.display = d.role === 'viewer' ? '' : 'none';
    document.body.classList.toggle('role-viewer', nextRole === 'viewer');
    $('sMedia').textContent = d.media_count ?? 0;
    if (d.base_url){ $('dBase').textContent = d.base_url; $('inBase').value = d.base_url; }
    if ($('rtVersion')) $('rtVersion').textContent = d.version ? ('v' + d.version) : '—';
    if ($('rtUptime')) $('rtUptime').textContent = d.uptime_sec != null ? fmtUptime(d.uptime_sec) : '—';
    if ($('rtConcurrency')) $('rtConcurrency').textContent = d.concurrency ? `${d.concurrency.in_use ?? 0} / ${d.concurrency.limit ?? 1}` : '—';
    if ($('rtActiveTasks')) $('rtActiveTasks').textContent = String(d.active_tasks ?? 0);
    if ($('rtMediaBytes')) $('rtMediaBytes').textContent = d.media_bytes != null ? fmtBytes(d.media_bytes) : '—';
  }catch(e){
    if (mySeq !== _statusSeq || (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen)) return;
    if (authOK === false){
      $('pSvc').className = 'pill';
      $('pSvc').innerHTML = '<span class="led"></span>服务 <b>待登录</b>';
    } else {
      $('pSvc').className = 'pill off';
      $('pSvc').innerHTML = '<span class="led"></span>服务 <b>' + esc(String(e.message).slice(0,28)) + '</b>';
    }
  }finally{
    if (mySeq === _statusSeq) _statusInFlightGen = null;
  }
}

function renderSvgBarChart(containerId, items, labelKey, valueKey, color){
  const el = $(containerId);
  if (!el) return;
  if (!items || !items.length){
    el.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:18px 0;text-align:center">暂无调用数据</div>';
    return;
  }
  const maxVal = Math.max(1, ...items.map(x => Number(x[valueKey] || 0)));
  const w = Math.max(240, items.length * 24);
  const h = 110;
  const padB = 22, padT = 12;
  const barArea = h - padB - padT;
  const step = w / items.length;
  const bw = Math.max(4, Math.min(18, step - 4));
  const bars = items.map((x, i) => {
    const val = Number(x[valueKey] || 0);
    const okVal = Number(x.ok || 0);
    const bh = Math.round((val / maxVal) * barArea);
    const okh = val > 0 ? Math.round((okVal / maxVal) * barArea) : 0;
    const cx = i * step + (step - bw) / 2;
    const lbl = String(x[labelKey] || '').slice(-5);
    const showLbl = items.length <= 12 || i % Math.ceil(items.length / 8) === 0 || i === items.length - 1;
    const tip = `${x[labelKey] || ''}: ${val} 次 (成功 ${okVal} / 失败 ${Number(x.fail || 0)})`;
    return `<g><title>${esc(tip)}</title>` +
      `<rect x="${cx.toFixed(1)}" y="${(h - padB - bh).toFixed(1)}" width="${bw.toFixed(1)}" height="${bh}" rx="2" fill="var(--bad)" opacity="0.75"/>` +
      `<rect x="${cx.toFixed(1)}" y="${(h - padB - okh).toFixed(1)}" width="${bw.toFixed(1)}" height="${okh}" rx="2" fill="${color}"/>` +
      (showLbl ? `<text x="${(cx + bw / 2).toFixed(1)}" y="${h - 6}" text-anchor="middle" fill="var(--muted)" font-size="9">${esc(lbl)}</text>` : '') +
      `</g>`;
  }).join('');
  el.innerHTML = `<svg viewBox="0 0 ${w} ${h}" style="width:100%;height:110px;display:block" preserveAspectRatio="none">${bars}</svg>`;
}

function renderAnRows(bodyId, rows){
  const body = $(bodyId);
  if (!body) return;
  if (!rows || !rows.length) {
    body.innerHTML = '<tr><td colspan="4" class="empty">暂无数据</td></tr>';
    return;
  }
  body.innerHTML = rows.slice(0, 8).map(r =>
    `<tr><td class="mono ellip" style="max-width:130px" title="${esc(r.name || r.id)}">${esc(r.name || r.id)}</td>` +
    `<td class="mono">${r.calls || 0}</td>` +
    `<td class="mono">${r.success_rate ?? 0}%</td>` +
    `<td class="mono">${r.avg_latency_ms ? (r.avg_latency_ms / 1000).toFixed(1) + 's' : '—'}</td></tr>`
  ).join('');
}

async function loadAnalytics(){
  if (!$('analyticsPanel')) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const days = Number($('analyticsDays')?.value || 7);
    const d = await api('/admin/analytics?days=' + encodeURIComponent(days));
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const tot = d.totals || {};
    const kpis = $('analyticsKpis');
    if (kpis) {
      kpis.innerHTML = [
        ['总调用', String(tot.calls ?? 0)],
        ['成功', String(tot.ok ?? 0)],
        ['失败', String(tot.fail ?? 0)],
        ['成功率', `${tot.success_rate ?? 0}%`],
        ['平均耗时', tot.avg_latency_ms ? `${(tot.avg_latency_ms / 1000).toFixed(1)}s` : '—'],
        ['P50 延迟', tot.p50_ms ? `${(tot.p50_ms / 1000).toFixed(1)}s` : '—'],
        ['P95 延迟', tot.p95_ms ? `${(tot.p95_ms / 1000).toFixed(1)}s` : '—'],
        ['P99 延迟', tot.p99_ms ? `${(tot.p99_ms / 1000).toFixed(1)}s` : '—'],
      ].map(([k, v]) => `<div style="padding:10px 12px;border:1px solid var(--line);border-radius:9px;background:var(--bg2)"><div style="font-size:11px;color:var(--muted)">${esc(k)}</div><div class="mono" style="font-size:16px;font-weight:600;margin-top:2px">${esc(v)}</div></div>`).join('');
    }
    const failBox = $('analyticsFailReasons');
    if (failBox) {
      const reasons = Object.entries(d.failure_reasons || {});
      if (!reasons.length) {
        failBox.innerHTML = '<span style="font-size:12px;color:var(--muted)">暂无失败记录</span>';
      } else {
        const maxVal = Math.max(1, ...reasons.map(([, v]) => Number(v) || 0));
        failBox.innerHTML = reasons.map(([k, v]) => {
          const pct = Math.max(4, Math.round((Number(v) / maxVal) * 100));
          return `<div style="display:flex;align-items:center;gap:8px;font-size:12px;margin:4px 0">` +
            `<span class="mono" style="min-width:120px;color:var(--muted)">${esc(k)}</span>` +
            `<div style="flex:1;height:8px;border-radius:999px;background:var(--line);overflow:hidden">` +
            `<div style="width:${pct}%;height:100%;background:var(--bad);border-radius:999px"></div></div>` +
            `<span class="mono" style="min-width:34px;text-align:right">${Number(v) || 0}</span></div>`;
        }).join('');
      }
    }
    renderSvgBarChart('analyticsDailyChart', d.daily_series || [], 'date', 'calls', 'var(--accent)');
    renderSvgBarChart('analyticsHourlyChart', d.hourly_24h || [], 'hour', 'calls', 'var(--ok)');
    renderAnRows('anModelBody', d.by_model);
    renderAnRows('anKeyBody', d.by_key);
    renderAnRows('anAccBody', d.by_account);
  }catch(_){}
}

async function loadMaintenance(){
  if (!$('maintenancePanel')) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const d = await api('/admin/maintenance');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if ($('mtInterval')) $('mtInterval').value = String(d.keepalive_interval_min || 15);
    if ($('mtHour')) $('mtHour').value = String(d.daily_digest_hour ?? 9);
    if ($('mtDigestEnabled')) $('mtDigestEnabled').checked = !!d.daily_digest_enabled;
    if ($('mtQuotaRefresh')) $('mtQuotaRefresh').checked = !!d.daily_quota_refresh;
    if ($('mtAutoDisableExpired')) $('mtAutoDisableExpired').checked = !!d.auto_disable_expired;
    if ($('mtChatCacheTtl')) $('mtChatCacheTtl').value = String(d.chat_cache_ttl ?? 0);
    const cw = d.credit_weights || {};
    if ($('mtWtChat')) $('mtWtChat').value = String(cw.chat ?? 1);
    if ($('mtWtImage')) $('mtWtImage').value = String(cw.image ?? 5);
    if ($('mtWtVideo')) $('mtWtVideo').value = String(cw.video ?? 20);
    if ($('mtLastDigest')) $('mtLastDigest').textContent = d.last_digest_date ? `上次日报发送日期：${d.last_digest_date}` : '尚未推送过日报';
  }catch(_){}
}

async function saveMaintenance(){
  const payload = {
    keepalive_interval_min: Number($('mtInterval')?.value || 15),
    daily_digest_hour: Number($('mtHour')?.value ?? 9),
    daily_digest_enabled: !!$('mtDigestEnabled')?.checked,
    daily_quota_refresh: !!$('mtQuotaRefresh')?.checked,
    auto_disable_expired: !!$('mtAutoDisableExpired')?.checked,
    chat_cache_ttl: Number($('mtChatCacheTtl')?.value || 0),
    credit_weights: {
      chat: Number($('mtWtChat')?.value ?? 1),
      image: Number($('mtWtImage')?.value ?? 5),
      video: Number($('mtWtVideo')?.value ?? 20),
    },
  };
  try{
    await api('/admin/maintenance', {method:'PUT', body: JSON.stringify(payload)});
    toast('维护与日报设置已保存', 'ok');
    loadMaintenance();
  }catch(e){ toast('保存失败：' + e.message, 'bad'); }
}

async function sendDigestNow(){
  try{
    await api('/admin/maintenance/digest-now', {method:'POST'});
    toast('✓ 日报已推送到 Webhook', 'ok');
    loadMaintenance();
  }catch(e){ toast('推送失败：' + e.message, 'bad'); }
}

async function clearChatCache(){
  try{
    const r = await api('/admin/cache/clear', {method:'POST'});
    toast(`✓ 已清空对话缓存（${r.cleared || 0} 条）`, 'ok');
  }catch(e){ toast('清空失败：' + e.message, 'bad'); }
}

async function exportBackup(){
  const includeSecrets = !!$('bkIncludeSecrets')?.checked;
  if (includeSecrets && !confirm('确定导出包含明文 Cookie、子密钥与代理密码的完整备份？请妥善离线保管。')) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const data = await api('/admin/backup/export', {method:'POST', body: JSON.stringify({include_secrets: includeSecrets})});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const blob = new Blob([JSON.stringify(data, null, 2)], {type: 'application/json;charset=utf-8'});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `muse2api-backup-${includeSecrets ? 'full' : 'redacted'}-${Date.now()}.json`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    toast('备份文件已导出', 'ok');
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast('导出失败：' + e.message, 'bad');
  }
}

async function importBackupFile(input){
  const f = input?.files?.[0];
  if (!f) return;
  const mode = $('bkImportMode')?.value || 'merge';
  if (mode === 'replace' && !confirm('覆盖导入将替换现有账号/密钥/代理/收藏配置，确定继续？')) { input.value = ''; return; }
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const text = await f.text();
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const bundle = JSON.parse(text);
    const r = await api('/admin/backup/import', {method:'POST', body: JSON.stringify({backup: bundle, mode})});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast(`✓ 恢复完成（${mode}）：账号 ${r.imported?.accounts || 0}、密钥 ${r.imported?.api_keys || 0}、代理 ${r.imported?.proxies || 0}`, 'ok');
    refreshAll();
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast('恢复失败：' + e.message, 'bad');
  }
  finally{ input.value = ''; }
}

async function loadS3Config(){
  if (!$('s3Panel')) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const d = await api('/admin/storage/s3');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if ($('s3Enabled')) $('s3Enabled').checked = !!d.enabled;
    if ($('s3Endpoint')) $('s3Endpoint').value = d.endpoint_url || '';
    if ($('s3Region')) $('s3Region').value = d.region || 'auto';
    if ($('s3Bucket')) $('s3Bucket').value = d.bucket || '';
    if ($('s3Prefix')) $('s3Prefix').value = d.prefix || 'muse2api/';
    if ($('s3AccessKey')) $('s3AccessKey').value = d.access_key || '';
    if ($('s3SecretKey')) $('s3SecretKey').value = '';
    if ($('s3PublicBase')) $('s3PublicBase').value = d.public_url_base || '';
    if ($('s3DeleteLocal')) $('s3DeleteLocal').checked = !!d.delete_local;
    if ($('s3SecretState')) $('s3SecretState').textContent = d.has_secret_key ? '已保存 Secret Key' : '';
  }catch(_){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if ($('s3Enabled')) $('s3Enabled').checked = false;
    if ($('s3DeleteLocal')) $('s3DeleteLocal').checked = false;
    if ($('s3Endpoint')) $('s3Endpoint').value = '';
    if ($('s3Bucket')) $('s3Bucket').value = '';
    if ($('s3AccessKey')) $('s3AccessKey').value = '';
    if ($('s3SecretKey')) $('s3SecretKey').value = '';
    if ($('s3PublicBase')) $('s3PublicBase').value = '';
    if ($('s3SecretState')) $('s3SecretState').textContent = '';
  }
}
async function saveS3Config(){
  const payload = {
    enabled: !!$('s3Enabled')?.checked,
    endpoint_url: ($('s3Endpoint')?.value || '').trim(),
    region: ($('s3Region')?.value || 'auto').trim(),
    bucket: ($('s3Bucket')?.value || '').trim(),
    prefix: ($('s3Prefix')?.value || 'muse2api/').trim(),
    access_key: ($('s3AccessKey')?.value || '').trim(),
    public_url_base: ($('s3PublicBase')?.value || '').trim(),
    delete_local: !!$('s3DeleteLocal')?.checked,
  };
  const sk = ($('s3SecretKey')?.value || '').trim();
  if (sk) payload.secret_key = sk;
  try{
    await api('/admin/storage/s3', {method:'PUT', body: JSON.stringify(payload)});
    toast('对象存储设置已保存', 'ok');
    loadS3Config();
  }catch(e){ toast('保存失败：' + e.message, 'bad'); }
}
async function testS3Config(){
  try{
    const r = await api('/admin/storage/s3/test', {method:'POST'});
    toast(`✓ S3 写入测试成功`, 'ok');
  }catch(e){ toast('测试失败：' + e.message, 'bad'); }
}

let _s3SyncInFlight = false;
async function syncAllMediaToS3(){
  if (_s3SyncInFlight) return;
  if (!confirm('将本地尚未同步的媒体文件补传至已启用的 S3/R2（单次最多 50 个）？')) return;
  _s3SyncInFlight = true;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const r = await api('/admin/storage/s3/sync-all', {method:'POST', body: JSON.stringify({limit: 50, force: false})});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast(`补传完成：成功 ${r.synced || 0}，跳过 ${r.skipped || 0}，失败 ${r.failed || 0}`, r.failed ? 'warn' : 'ok');
    if (typeof loadMedia === 'function') loadMedia();
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast('补传失败：' + e.message, 'bad');
  }finally{ _s3SyncInFlight = false; }
}

let _selfCheckInFlight = false;
async function runSelfCheck(){
  if (_selfCheckInFlight) return;
  _selfCheckInFlight = true;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  const box = $('selfCheckBox');
  if (box) { box.style.display = 'block'; box.textContent = '正在执行全站体检…'; }
  try{
    const d = await api('/admin/self-check');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if (!box) return;
    const scoreCls = d.score >= 85 ? 'ok' : d.score >= 60 ? 'warn' : 'bad';
    const rows = (d.checks || []).map(c => {
      const cls = c.status === 'ok' ? 'ok' : c.status === 'warn' ? 'warn' : 'bad';
      return `<div style="display:flex;gap:8px;align-items:center;padding:3px 0;border-bottom:1px solid var(--line)">` +
        `<span class="badge ${cls} mono">${esc(c.status.toUpperCase())}</span>` +
        `<b>${esc(c.label)}</b><span style="color:var(--muted);flex:1">${esc(c.detail)}</span></div>`;
    }).join('');
    box.innerHTML = `<div style="margin-bottom:6px"><b>体检评分：</b><span class="badge ${scoreCls} mono">${d.score}/100</span></div>${rows}`;
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    if (box) box.textContent = '体检失败：' + e.message;
  }finally{ _selfCheckInFlight = false; }
}

async function exportAnalyticsCsv(){
  try{
    const days = Number($('analyticsDays')?.value || 7);
    const headers = {};
    if (KEY) headers['Authorization'] = 'Bearer ' + KEY;
    const res = await fetch('/admin/analytics/export?format=csv&days=' + encodeURIComponent(days), {headers});
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `muse2api-analytics-${days}d.csv`;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 200);
    toast('统计报表 CSV 已导出', 'ok');
  }catch(e){ toast('导出失败：' + e.message, 'bad'); }
}

async function loadNodes(){
  const body = $('nodesBody');
  if (!body) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const d = await api('/admin/nodes');
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const nodes = d.nodes || [];
    if ($('nodesCount')) $('nodesCount').textContent = nodes.length;
    if (!nodes.length){
      body.innerHTML = '<tr><td colspan="5" class="empty">暂无远端节点</td></tr>';
      return;
    }
    const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
    body.innerHTML = nodes.map(n => {
      const sid = esc(encodeURIComponent(String(n.id)));
      const st = n.status || {};
      const badge = !st.checked_at ? '<span class="badge mute">未测试</span>'
        : st.ok ? `<span class="badge ok">✓ ${esc(st.message || '在线')}</span> <span class="mono" style="font-size:11px;color:var(--muted)">${st.latency_ms || 0}ms</span>`
        : `<span class="badge bad">✗ ${esc(st.message || '离线')}</span>`;
      const acts = isViewer
        ? '<span class="mono" style="font-size:11px;color:var(--muted)">只读</span>'
        : `<button type="button" class="ghost mini" data-node-act="test" data-node-id="${sid}">测试</button> <button type="button" class="danger mini" data-node-act="del" data-node-id="${sid}">删除</button>`;
      return `<tr><td><b>${esc(n.name)}</b></td><td class="mono">${esc(n.base_url)}</td><td class="mono">${n.weight || 1}</td><td>${badge}</td><td>${acts}</td></tr>`;
    }).join('');
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    body.innerHTML = `<tr><td colspan="5" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

$('nodesBody')?.addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-node-act]');
  if (!btn) return;
  const nid = btn.dataset.nodeId || '';
  if (btn.dataset.nodeAct === 'test') testNode(nid);
  else if (btn.dataset.nodeAct === 'del') delNode(nid);
});
async function addNode(){
  const payload = {
    name: ($('ndName')?.value || '').trim(),
    base_url: ($('ndBase')?.value || '').trim(),
    api_key: ($('ndKey')?.value || '').trim(),
    weight: Number($('ndWeight')?.value || 1),
  };
  if (!payload.base_url || !payload.api_key) return toast('请填写节点 Base URL 与 API Key', 'warn');
  try{
    await api('/admin/nodes', {method:'POST', body: JSON.stringify(payload)});
    if ($('ndName')) $('ndName').value = '';
    if ($('ndBase')) $('ndBase').value = '';
    if ($('ndKey')) $('ndKey').value = '';
    toast('已添加远端节点', 'ok');
    loadNodes();
  }catch(e){ toast('添加失败：' + e.message, 'bad'); }
}
let _testAllNodesInFlight = false;
async function testAllNodes(){
  if (_testAllNodesInFlight) return;
  _testAllNodesInFlight = true;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const r = await api('/admin/nodes/test-all', {method:'POST'});
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast(`节点批量测速完成：在线 ${r.online || 0} / 离线 ${r.offline || 0}（共 ${r.total || 0}）`, (r.offline || 0) > 0 ? 'warn' : 'ok');
    loadNodes();
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    toast('批量测速失败：' + e.message, 'bad');
  }finally{ _testAllNodesInFlight = false; }
}
async function testNode(encId){
  try{
    const r = await api('/admin/nodes/' + encodeURIComponent(decodeURIComponent(encId)) + '/test', {method:'POST'});
    toast(r.ok ? `✓ 节点在线 (${r.status?.latency_ms || 0}ms)` : `✗ 节点异常：${r.status?.message || ''}`, r.ok ? 'ok' : 'bad');
    loadNodes();
  }catch(e){ toast('测试失败：' + e.message, 'bad'); }
}
async function delNode(encId){
  if (!confirm('确定删除该远端节点？')) return;
  try{
    await api('/admin/nodes/' + encodeURIComponent(decodeURIComponent(encId)), {method:'DELETE'});
    toast('已删除节点', 'ok');
    loadNodes();
  }catch(e){ toast('删除失败：' + e.message, 'bad'); }
}

async function loadRequests(){
  const body = $('reqBody');
  if (!body) return;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  try{
    const st = $('reqStatusFilter')?.value || '';
    const q = ($('reqSearch')?.value || '').trim();
    const params = new URLSearchParams({limit: '50'});
    if (st) params.set('status', st);
    if (q) params.set('q', q);
    const d = await api('/admin/requests?' + params.toString());
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    const rows = d.requests || [];
    if ($('reqCount')) $('reqCount').textContent = d.total ?? rows.length;
    if (!rows.length){
      body.innerHTML = '<tr><td colspan="8" class="empty">暂无请求记录</td></tr>';
      return;
    }
    body.innerHTML = rows.map(r => {
      const cls = r.status >= 500 ? 'bad' : r.status >= 400 ? 'warn' : 'ok';
      return `<tr><td class="mono">${fmtTime(r.ts)}</td><td class="mono">${esc(r.method)}</td><td class="mono">${esc(r.path)}</td>` +
        `<td><span class="badge ${cls} mono">${r.status}</span></td><td class="mono">${r.latency_ms}ms</td>` +
        `<td class="mono">${esc(r.client_ip || '—')}</td><td class="mono">${esc(r.key_hint || '—')}</td>` +
        `<td class="mono" style="font-size:11px;color:var(--muted)">${esc(r.request_id || '—')}</td></tr>`;
    }).join('');
  }catch(e){
    if (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) return;
    body.innerHTML = `<tr><td colspan="8" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

let _adminEventAbort = null;
let _adminEventTimer = null;
let _adminEventRetryMs = 5000;
function stopAdminEventStream(){
  if (_adminEventTimer) { clearTimeout(_adminEventTimer); _adminEventTimer = null; }
  if (_adminEventAbort) { _adminEventAbort.abort(); _adminEventAbort = null; }
  const liveEl = $('live');
  if (liveEl) liveEl.innerHTML = '<span class="led"></span>自动刷新';
}
function startAdminEventStream(){
  if (!KEY && authOK !== true) return;
  if (authOK === false) return;
  if (_adminEventForbiddenKey !== null && _adminEventForbiddenKey === KEY) return;
  if (_adminEventAbort) return;
  if (_adminEventTimer) { clearTimeout(_adminEventTimer); _adminEventTimer = null; }
  const ctrl = new AbortController();
  _adminEventAbort = ctrl;
  const reqKey = KEY;
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  const liveEl = $('live');
  const sseHeaders = KEY ? {Authorization: 'Bearer ' + KEY} : {};
  fetch('/admin/events', {headers: sseHeaders, signal: ctrl.signal})
    .then(async res => {
      if (ctrl.signal.aborted || _adminEventAbort !== ctrl || reqKey !== KEY || (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen)) {
        res.body?.cancel?.().catch(() => {});
        return;
      }
      if (res.status === 401 || res.status === 403) {
        res.body?.cancel?.().catch(() => {});
        _adminEventAbort = null;
        if (res.status === 403) {
          _adminEventForbiddenKey = reqKey;
          if (liveEl) liveEl.innerHTML = '<span class="led"></span>未授权';
          return;
        }
        if (typeof setAuth === 'function') setAuth(false);
        if (liveEl) liveEl.innerHTML = '<span class="led"></span>未授权';
        return;
      }
      if (!res.ok || !res.body) {
        res.body?.cancel?.().catch(() => {});
        throw new Error('HTTP ' + res.status);
      }
      _adminEventRetryMs = 5000;
      if (liveEl) liveEl.innerHTML = '<span class="led"></span>实时连接';
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      while (true) {
        const {value, done} = await reader.read();
        if (ctrl.signal.aborted || _adminEventAbort !== ctrl || reqKey !== KEY || (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen)) {
          try { reader.cancel().catch(() => {}); } catch(_) {}
          return;
        }
        if (done) break;
        buf += dec.decode(value, {stream: true});
        const frames = buf.split(/\r?\n\r?\n/);
        buf = frames.pop() || '';
        for (const frame of frames) {
          const evMatch = frame.match(/^event:\s*(\S+)/m);
          const evType = evMatch ? evMatch[1] : '';
          if (evType === 'task_updated' && typeof loadTasks === 'function' && $('tab-tasks')?.classList.contains('active')) loadTasks();
          else if (evType === 'account_updated' && typeof loadPool === 'function') loadPool();
          else if (evType === 'audit' && typeof loadAuditLog === 'function' && $('tab-settings')?.classList.contains('active')) loadAuditLog();
        }
      }
      throw new Error('SSE closed');
    })
    .catch(() => {
      if (ctrl.signal.aborted || _adminEventAbort !== ctrl || reqKey !== KEY || (typeof _sessionGen !== 'undefined' && _sessionGen !== myGen)) return;
      if (liveEl) liveEl.innerHTML = '<span class="led"></span>自动刷新';
      const wait = _adminEventRetryMs;
      _adminEventRetryMs = Math.min(30000, _adminEventRetryMs * 1.5);
      _adminEventAbort = null;
      if (!document.hidden && authOK !== false) _adminEventTimer = setTimeout(startAdminEventStream, wait);
    });
}
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && authOK !== false) {
    _adminEventRetryMs = 5000;
    startAdminEventStream();
  }
});

async function refreshAll(){
  const myGen = typeof _sessionGen !== 'undefined' ? _sessionGen : 0;
  await loadStatus(true);
  if ((typeof _sessionGen !== 'undefined' && _sessionGen !== myGen) || authOK === false) return;
  const isViewer = typeof currentRole !== 'undefined' && currentRole === 'viewer';
  loadPool();
  if (typeof loadProxies === 'function') loadProxies();
  if (!isViewer) {
    loadApikey();
    if (typeof loadApiKeys === 'function') loadApiKeys();
    if (typeof loadWebhook === 'function') loadWebhook();
    if (typeof loadS3Config === 'function') loadS3Config();
  } else if ($('apiKeyBody')) {
    $('apiKeyBody').innerHTML = '<tr><td colspan="8" class="empty">只读观察者模式无法查看或管理密钥</td></tr>';
  }
  if (typeof loadWebhookDeliveries === 'function') loadWebhookDeliveries();
  if (typeof loadAuditLog === 'function') loadAuditLog();
  if (typeof loadServerLogs === 'function') loadServerLogs();
  if (typeof loadTemplates === 'function') loadTemplates();
  if (typeof renderCanvasKeySelect === 'function') renderCanvasKeySelect();
  loadAnalytics();
  loadMaintenance();
  loadNodes();
  loadRequests();
  loadRepoStatus(false);
  startAdminEventStream();
}

refreshAll();
setInterval(() => {
  if (document.hidden || authOK === false) return;
  loadStatus(); loadPool();
  if ($('tab-tasks').classList.contains('active') && !$('btnLoadMoreTasks').disabled) loadTasks();
}, 8000);
setInterval(() => {
  if (document.hidden || authOK === false) return;
  loadRepoStatus(false);
}, 60000);
