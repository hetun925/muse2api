/* ================= 基础 ================= */
const $ = id => document.getElementById(id);
function _lsGet(k){ try{ return localStorage.getItem(k); }catch(e){ return null; } }
function _lsSet(k, v){ try{ localStorage.setItem(k, v); return true; }catch(e){ return false; } }
const KEY_STORE = 'muse2api_key';
const _urlKey = new URLSearchParams(location.search).get('key') || '';
let KEY = _lsGet(KEY_STORE) || _urlKey || '';
if (_urlKey) {
  try {
    const u = new URL(location.href);
    u.searchParams.delete('key');
    history.replaceState(null, '', u.pathname + (u.search ? u.search : '') + u.hash);
  } catch (e) { /* ignore */ }
}
$('key').value = KEY;
$('dBase').textContent = location.origin + '/v1';

/* 登录状态：控制提示条和 Key 输入框高亮 */
let authOK = null;
function setAuth(ok){
  if (authOK === ok) return;
  authOK = ok;
  $('authBanner').classList.toggle('show', !ok);
  $('keyBox').classList.toggle('ok', ok);
  $('keyBox').classList.toggle('miss', !ok);
  $('keyLbl').textContent = ok ? '✓ 已登录' : KEY ? 'API Key 无效' : 'API Key 必填';
}

let keyAttempt = 0;
$('key').addEventListener('input', event => {
  ++keyAttempt; // Ignore pending validation if the user edits the field.
  if (event.inputType === 'insertFromPaste' && event.target.value.trim()) saveKey(false);
});
$('key').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.isComposing) saveKey();
});

async function saveKey(remember = true){
  const candidate = $('key').value.trim();
  const attempt = ++keyAttempt;
  if (!candidate){
    KEY = '';
    localStorage.removeItem(KEY_STORE);
    authOK = null;
    setAuth(false);
    toast('已清除 API Key', 'warn');
    return;
  }
  // Validate before replacing a working key or writing to browser storage.
  try {
    const r = await fetch('/admin/status', {headers:{Authorization:'Bearer ' + candidate}});
    if (attempt !== keyAttempt) return;
    if (r.status === 401){
      $('key').value = KEY;
      return toast('密钥无效，请检查粘贴的内容', 'bad');
    }
    if (!r.ok || typeof (await r.json()).browser_running !== 'boolean') throw new Error();
  } catch (e) {
    if (attempt === keyAttempt) toast('无法验证密钥，请稍后重试', 'warn');
    return;
  }
  if (attempt !== keyAttempt) return;
  KEY = candidate;
  setAuth(true);
  if (remember){
    try {
      localStorage.setItem(KEY_STORE, KEY);
      toast('API Key 已保存到本机浏览器，下次打开自动带上', 'ok');
    } catch (e) { toast('本页已登录，浏览器未能保存密钥', 'warn'); }
  } else {
    toast('已验证，仅本页有效。点击「保存」可记住密钥', 'ok');
  }
  refreshAll();
}

function toast(msg, kind){
  const d = document.createElement('div');
  d.className = 'toast ' + (kind || '');
  d.textContent = msg;
  $('toasts').appendChild(d);
  setTimeout(() => { d.style.opacity = '0'; d.style.transition = '.3s'; }, 3600);
  setTimeout(() => d.remove(), 4000);
}

async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({'Content-Type':'application/json'}, opts.headers || {});
  const requestKey = KEY;
  const checksAuth = ['/admin/status', '/admin/accounts', '/admin/apikey'].includes(path);
  if (requestKey) opts.headers['Authorization'] = 'Bearer ' + requestKey;
  const r = await fetch(path, opts);
  const txt = await r.text();
  let data; try { data = JSON.parse(txt); } catch(e){ data = null; }
  // Public update checks, proxy errors and responses for previous keys cannot prove login.
  if (checksAuth && requestKey === KEY){
    if (r.status === 401) setAuth(false);
    else if (r.ok && data) setAuth(true);
  }
  if (r.status === 401){
    throw new Error('API Key 未填写或填写错误');
  }
  if (!r.ok) {
    let msg = '';
    if (data) {
      if (typeof data.detail === 'string') msg = data.detail;
      else if (Array.isArray(data.detail)) msg = data.detail.map(e => e.msg || 'Invalid value').join('; ');
      else if (typeof data.message === 'string') msg = data.message;
      else if (data.error) msg = typeof data.error === 'string' ? data.error : (data.error.message || JSON.stringify(data.error));
    }
    if (!msg && txt) {
      const statusHints = {
        400: '请求参数有误 (HTTP 400)，请检查输入内容',
        403: '服务器拒绝了该请求 (HTTP 403)，请确认登录状态与访问权限',
        404: '接口不存在 (HTTP 404)，可能是版本不匹配，请刷新页面或更新服务端',
        409: '账号或任务正在使用中，请稍后重试 (HTTP 409)',
        405: '服务端不支持该请求方式 (HTTP 405)，请刷新页面或更新服务端',
        413: '提交内容过大 (HTTP 413)，请减少本次提交的数据量后重试',
        429: '请求过于频繁 (HTTP 429)，请稍等片刻后重试',
        500: '服务端内部错误 (HTTP 500)，请稍后重试或查看服务器日志',
        502: '服务返回网关错误 (HTTP 502)，请稍后重试；持续失败请查看服务器日志',
        503: '服务暂时不可用 (HTTP 503)，可能正在重启或过载，请稍后重试',
        504: '网关超时 (HTTP 504)，上游处理时间过长，请稍后重试或调整反代超时设置',
      };
      msg = statusHints[r.status] || ('服务返回了无法解析的响应 (HTTP ' + r.status + ')，请稍后重试或查看服务器日志');
    }
    throw new Error(msg || ('HTTP ' + r.status));
  }
  return data;
}

function esc(s){
  return String(s == null ? '' : s).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmtBytes(n){
  if (!n && n !== 0) return '—';
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n/1024).toFixed(1) + ' KB';
  return (n/1048576).toFixed(2) + ' MB';
}
function fmtTime(ts){
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function fmtDateLocal(ts){
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2,'0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())}`;
}
function safeUrl(u){
  const s = String(u == null ? '' : u).trim();
  if ((s.startsWith('/') && !s.startsWith('//')) || /^https?:\/\//i.test(s)) return s;
  return '#';
}
function ago(ts){
  if (!ts) return '从未';
  const s = Math.max(0, Math.floor(Date.now()/1000) - ts);
  if (s < 60) return s + ' 秒前';
  if (s < 3600) return Math.floor(s/60) + ' 分钟前';
  if (s < 86400) return Math.floor(s/3600) + ' 小时前';
  return Math.floor(s/86400) + ' 天前';
}
function cp(el){
  const t = el.parentElement.innerText.replace(/^(复制|Copy)\n?/, '');
  copyText(t);
}

/* ================= 页签 ================= */
function goTab(name){
  const b = document.querySelector(`nav.tabs button[data-t="${name}"]`);
  if (b) b.click();
}
function setCookieOpt(opt){
  document.querySelectorAll('.subtab[data-copt]').forEach(b => {
    const on = b.dataset.copt === opt;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.copt-panel[data-copt-panel]').forEach(p => {
    p.classList.toggle('active', p.dataset.coptPanel === opt);
  });
  document.querySelectorAll('.copt-meta[data-copt-meta]').forEach(m => {
    m.classList.toggle('active', m.dataset.coptMeta === opt);
  });
  if (opt === 'cli' && $('inBase')) $('cmdText').textContent = buildCmd($('inBase').value);
}
document.querySelectorAll('nav.tabs button').forEach(b => {
  b.onclick = () => {
    closeMediaPreview();
    document.querySelectorAll('nav.tabs button').forEach(x => x.classList.remove('active'));
    document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
    b.classList.add('active');
    $('tab-' + b.dataset.t).classList.add('active');
    if (b.dataset.t === 'tasks') loadTasks();
    if (b.dataset.t === 'media') loadMedia();
    if (b.dataset.t === 'settings') { loadApiKeys(); if (typeof loadAuditLog === 'function') loadAuditLog(); }
    if (b.dataset.t === 'cookie') $('cmdText').textContent = buildCmd($('inBase').value);
  };
});
(() => {
  const hdr = document.querySelector('body > header');
  if (!hdr) return;
  const sync = () => document.documentElement.style.setProperty('--header-h', Math.ceil(hdr.getBoundingClientRect().height) + 'px');
  sync();
  if (typeof ResizeObserver !== 'undefined') new ResizeObserver(sync).observe(hdr);
  window.addEventListener('resize', sync);
})();

/* ================= 接入信息 / API Key ================= */
let realKey = '';
let keyShown = false;

async function loadApikey(){
  try{
    const d = await api('/admin/apikey');
    realKey = d.api_key || '';
    $('inBase').value = d.base_url || (location.origin + '/v1');
    renderKey();
    fillExtFields(d.base_url);
    $('cmdText').textContent = buildCmd(d.base_url);
  }catch(e){
    $('inBase').value = location.origin + '/v1';
    fillExtFields(location.origin);
    $('cmdText').textContent = '（先在右上角填入 API Key，这里会生成完整命令）';
  }
}

function maskKey(k){
  if (!k) return '';
  return k.length <= 14 ? k : k.slice(0, 8) + '••••••••••••••' + k.slice(-4);
}
function renderKey(){
  $('inKey').value = keyShown ? realKey : maskKey(realKey);
  $('keyEye').textContent = keyShown ? '隐藏' : '显示';
}
function toggleKey(){ keyShown = !keyShown; renderKey(); }

function buildCmd(baseUrl){
  const root = (baseUrl || location.origin).replace(/\/v1\/?$/, '').replace(/\/+$/, '');
  return `python get_muse_cookie.py --base ${root} --key ${realKey || '你的API_KEY'} --label muse-01`;
}

async function copyText(v){
  if (!v) return toast('没有可复制的内容', 'warn');
  try{
    await navigator.clipboard.writeText(v);
    toast('已复制到剪贴板', 'ok');
  }catch(e){
    const ta = document.createElement('textarea');   // 非 https 时的兜底
    ta.value = v; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast('已复制到剪贴板', 'ok'); }
    catch(_){ toast('复制失败，请手动选中复制', 'warn'); }
    ta.remove();
  }
}
async function copyEl(id){ await copyText($(id).value); }
async function copyKey(){ await copyText(realKey); }
async function copyCmd(){ await copyText($('cmdText').textContent); }
async function copyExKey(){ await copyText($('exKey').value); }

/* 扩展方案：把 BASE URL / API Key 填进页面上的复制框 */
function fillExtFields(baseUrl){
  const root = (baseUrl || location.origin)
    .replace(/\/v1\/?$/i, '').replace(/\/+$/, '');
  if ($('exBase')) $('exBase').value = root;
  if ($('exKey')) $('exKey').value = realKey || '';
}
async function loadExtFiles(){
  const el = $('extFiles');
  if (!el) return;
  el.textContent = '读取中…';
  try{
    const d = await api('/admin/extension/files');
    const files = d.files || [];
    el.innerHTML = files.length
      ? `包含 ${files.length} 个文件：` + files.map(f => `<code>${esc(f)}</code>`).join('、')
      : '（扩展目录为空，请检查部署）';
  }catch(e){
    el.textContent = '读取失败：' + e.message;
  }
}

async function rotateKey(){
  if (!confirm('重新生成 API Key？\n\n旧 Key 会立即失效，已经接入的下游项目必须同步更新，否则会报 401。')) return;
  try{
    const d = await api('/admin/apikey/rotate', {method:'POST'});
    realKey = d.api_key;
    ++keyAttempt;
    KEY = d.api_key;
    const saved = _lsSet(KEY_STORE, KEY);
    $('key').value = KEY;
    keyShown = true; renderKey();
    fillExtFields($('inBase').value);
    $('cmdText').textContent = buildCmd($('inBase').value);
    toast(saved ? '已生成新 Key 并立即生效，本页已自动更新' : '已生成新 Key 并立即生效（浏览器本地存储不可用，请手动复制保存）', saved ? 'ok' : 'warn');
  }catch(e){ toast('生成失败：' + e.message, 'bad'); }
}

async function setCustomMasterKey(){
  const raw = prompt('输入新的管理员主 API Key（至少 8 位可见 ASCII 字符，不含空格）：', '');
  if (raw === null) return;
  const val = raw.trim();
  if (val.length < 8) return toast('自定义 API Key 长度至少 8 位', 'warn');
  try{
    const d = await api('/admin/apikey', {method:'PUT', body: JSON.stringify({api_key: val})});
    realKey = d.api_key;
    ++keyAttempt;
    KEY = d.api_key;
    _lsSet(KEY_STORE, KEY);
    $('key').value = KEY;
    keyShown = true; renderKey();
    fillExtFields($('inBase').value);
    $('cmdText').textContent = buildCmd($('inBase').value);
    toast('主 API Key 已更新并立即生效', 'ok');
  }catch(e){ toast('设置失败：' + e.message, 'bad'); }
}

/* ================= 多 API Key 与权限管理 ================= */
let _apiKeys = [];
let _apiKeyModels = [];

async function loadApiKeys(){
  const body = $('apiKeyBody');
  if (!body) return;
  try{
    const d = await api('/admin/apikeys');
    _apiKeys = d.api_keys || [];
    _apiKeyModels = d.models || [];
    if ($('apiKeyCount')) $('apiKeyCount').textContent = _apiKeys.length;
    renderApiKeys();
    if (typeof renderPlaygroundKeySelect === 'function') renderPlaygroundKeySelect();
  }catch(e){
    body.innerHTML = `<tr><td colspan="7" class="empty">加载失败：${esc(e.message)}</td></tr>`;
  }
}

function renderApiKeys(){
  const body = $('apiKeyBody');
  if (!body) return;
  if (!_apiKeys.length){
    body.innerHTML = '<tr><td colspan="7" class="empty">还没有子 API Key。点击右上角「+ 新建 API Key」创建并分配模型/账号权限。</td></tr>';
    return;
  }
  const accList = (typeof accounts !== 'undefined' && Array.isArray(accounts)) ? accounts : [];
  body.innerHTML = _apiKeys.map(k => {
    const safeId = esc(encodeURIComponent(String(k.id)));
    const modelsTxt = (k.allowed_models && k.allowed_models.length)
      ? k.allowed_models.map(m => `<span class="badge info" style="margin:1px">${esc(m)}</span>`).join(' ')
      : '<span class="badge mute">全部模型</span>';
    const accsTxt = (k.allowed_accounts && k.allowed_accounts.length)
      ? k.allowed_accounts.map(aid => {
          const hit = accList.find(a => a.id === aid);
          return `<span class="badge ok" style="margin:1px">${esc(hit ? hit.label : aid)}</span>`;
        }).join(' ')
      : '<span class="badge mute">全部账号</span>';
    const limits = [];
    if (k.rpm_limit > 0) limits.push(`${k.rpm_limit} RPM`);
    if (k.daily_limit > 0) limits.push(`今日 ${k.daily_count || 0}/${k.daily_limit}`);
    if (k.expires_at) {
      const expDay = fmtDateLocal(k.expires_at);
      limits.push(k.expired ? `已过期 ${expDay}` : `至 ${expDay}`);
    }
    const limitsHtml = limits.length
      ? `<div style="font-size:11px;margin-top:2px;color:${k.expired ? 'var(--bad)' : 'var(--muted)'}">${esc(limits.join(' · '))}</div>`
      : '';
    return `<tr>
      <td><b>${esc(k.name)}</b>${k.note ? `<div style="font-size:11px;color:var(--muted)">${esc(k.note)}</div>` : ''}${limitsHtml}</td>
      <td class="mono">${esc(k.masked_key || '')} <button type="button" class="ghost mini" data-ak-act="copy" data-ak-id="${safeId}">复制</button> <button type="button" class="ghost mini" data-ak-act="copycfg" data-ak-id="${safeId}">配置</button></td>
      <td>${modelsTxt}</td>
      <td>${accsTxt}</td>
      <td class="mono">${k.use_count || 0}${k.last_used ? `<br><small>${ago(k.last_used)}</small>` : ''}</td>
      <td><label class="switch"><input type="checkbox" data-ak-toggle="${safeId}" ${k.enabled ? 'checked' : ''}><span class="slider"></span></label></td>
      <td>
        <button type="button" class="ghost mini" data-ak-act="test" data-ak-id="${safeId}">测试</button>
        <button type="button" class="ghost mini" data-ak-act="rotate" data-ak-id="${safeId}">轮换</button>
        ${(k.daily_limit > 0 || k.daily_count > 0 || k.rpm_limit > 0) ? `<button type="button" class="ghost mini" data-ak-act="reset" data-ak-id="${safeId}">重置配额</button>` : ''}
        <button type="button" class="ghost mini" data-ak-act="edit" data-ak-id="${safeId}">编辑</button>
        <button type="button" class="danger mini" data-ak-act="del" data-ak-id="${safeId}">删除</button>
      </td>
    </tr>`;
  }).join('');
}

$('apiKeyBody')?.addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-ak-act]');
  if (!btn) return;
  const kid = decodeURIComponent(btn.dataset.akId || '');
  const act = btn.dataset.akAct;
  if (act === 'copy') {
    const hit = _apiKeys.find(x => x.id === kid);
    if (hit) copyText(hit.key);
  } else if (act === 'copycfg') {
    const hit = _apiKeys.find(x => x.id === kid);
    if (hit) {
      const base = ($('inBase')?.value || (location.origin + '/v1')).replace(/\/+$/, '');
      copyText(`BASE_URL: ${base}\nAPI_KEY: ${hit.key}`);
    }
  } else if (act === 'test') {
    testApiKey(kid);
  } else if (act === 'rotate') {
    rotateApiKey(kid);
  } else if (act === 'reset') {
    resetApiKeyUsage(kid);
  } else if (act === 'edit') {
    openApiKeyDialog(kid);
  } else if (act === 'del') {
    deleteApiKey(kid);
  }
});

$('apiKeyBody')?.addEventListener('change', (e) => {
  const cb = e.target.closest('input[data-ak-toggle]');
  if (!cb) return;
  const kid = decodeURIComponent(cb.dataset.akToggle || '');
  toggleApiKey(kid, cb.checked);
});

function openApiKeyDialog(kid){
  const dlg = $('apiKeyDialog');
  if (!dlg) return;
  const item = kid ? _apiKeys.find(x => x.id === kid) : null;
  $('apiKeyDialogTitle').textContent = item ? '编辑 API Key' : '新建 API Key';
  $('akId').value = item ? item.id : '';
  $('akName').value = item ? (item.name || '') : '';
  $('akSecret').value = '';
  $('akSecret').placeholder = item ? '留空保持原密钥不变，或输入新密钥' : '留空自动生成，或填写自定义密钥';
  $('akNote').value = item ? (item.note || '') : '';
  if ($('akRpm')) $('akRpm').value = item ? String(item.rpm_limit || 0) : '0';
  if ($('akDaily')) $('akDaily').value = item ? String(item.daily_limit || 0) : '0';
  if ($('akExpires')) {
    $('akExpires').value = (item && item.expires_at)
      ? fmtDateLocal(item.expires_at)
      : '';
  }
  $('akError').textContent = '';

  const selModels = new Set((item && item.allowed_models) || []);
  const mBox = $('akModelsBox');
  const models = _apiKeyModels.length ? _apiKeyModels : [
    {id:'muse-spark', name:'Muse Spark'},
    {id:'muse-image', name:'Muse Image'},
    {id:'muse-image-2.0', name:'Muse Image 2.0'},
    {id:'muse-video', name:'Muse Video'},
    {id:'muse-video-2.0', name:'Muse Video 2.0'},
  ];
  mBox.innerHTML = models.map(m =>
    `<label style="display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border:1px solid var(--line);border-radius:7px;font-size:12px;cursor:pointer">` +
    `<input type="checkbox" name="akModel" value="${esc(m.id)}" ${selModels.has(m.id) ? 'checked' : ''}>` +
    `<span>${esc(m.id)}</span></label>`
  ).join('');

  const selAccs = new Set((item && item.allowed_accounts) || []);
  const aBox = $('akAccountsBox');
  const accList = (typeof accounts !== 'undefined' && Array.isArray(accounts)) ? accounts : [];
  const existingIds = new Set(accList.map(a => a.id));
  const missingBound = Array.from(selAccs).filter(aid => !existingIds.has(aid));
  const boxes = accList.map(a =>
    `<label style="display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border:1px solid var(--line);border-radius:7px;font-size:12px;cursor:pointer">` +
    `<input type="checkbox" name="akAcc" value="${esc(a.id)}" ${selAccs.has(a.id) ? 'checked' : ''}>` +
    `<span>${esc(a.label)} <small style="color:var(--muted)">(${esc(a.id)})</small></span></label>`
  );
  for (const deadId of missingBound) {
    boxes.push(
      `<label style="display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border:1px solid var(--bad);border-radius:7px;font-size:12px;cursor:pointer">` +
      `<input type="checkbox" name="akAcc" value="${esc(deadId)}" checked>` +
      `<span style="color:var(--bad)">已删除账号 (${esc(deadId)})</span></label>`
    );
  }
  aBox.innerHTML = boxes.length
    ? boxes.join('')
    : '<span style="color:var(--muted);font-size:12px">暂无账号，请先在账号池导入。</span>';

  if (!dlg.open) dlg.showModal();
}

$('apiKeyForm')?.addEventListener('submit', async (e) => {
  e.preventDefault();
  const kid = $('akId').value.trim();
  const payload = {
    name: $('akName').value.trim(),
    allowed_models: Array.from(document.querySelectorAll('#akModelsBox input[name="akModel"]:checked')).map(x => x.value),
    allowed_accounts: Array.from(document.querySelectorAll('#akAccountsBox input[name="akAcc"]:checked')).map(x => x.value),
    rpm_limit: Number($('akRpm')?.value || 0) || 0,
    daily_limit: Number($('akDaily')?.value || 0) || 0,
    expires_at: ($('akExpires')?.value || '').trim() || null,
    note: $('akNote').value.trim(),
  };
  const secretVal = $('akSecret').value.trim();
  if (secretVal) payload.key = secretVal;
  const saveBtn = $('akSaveBtn');
  if (saveBtn) saveBtn.disabled = true;
  $('akError').textContent = '';
  try{
    if (kid) {
      await api('/admin/apikeys/' + encodeURIComponent(kid), {method:'PATCH', body: JSON.stringify(payload)});
      toast('API Key 已更新', 'ok');
    } else {
      await api('/admin/apikeys', {method:'POST', body: JSON.stringify(payload)});
      toast('API Key 已创建', 'ok');
    }
    $('apiKeyDialog').close();
    loadApiKeys();
  }catch(err){
    $('akError').textContent = err.message;
  }finally{
    if (saveBtn) saveBtn.disabled = false;
  }
});

async function toggleApiKey(kid, enabled){
  try{
    await api('/admin/apikeys/' + encodeURIComponent(kid), {method:'PATCH', body: JSON.stringify({enabled})});
    toast(enabled ? '已启用该 API Key' : '已禁用该 API Key', 'ok');
    loadApiKeys();
  }catch(e){ toast('操作失败：' + e.message, 'bad'); loadApiKeys(); }
}

async function testApiKey(kid){
  const hit = _apiKeys.find(x => x.id === kid);
  if (!hit) return;
  try{
    const res = await fetch('/v1/models', {headers: {'Authorization': 'Bearer ' + hit.key}});
    const txt = await res.text();
    let data = {};
    try { data = JSON.parse(txt); } catch(_) {}
    if (!res.ok) {
      const msg = data?.error?.message || data?.detail || `HTTP ${res.status}`;
      return toast(`✗ ${hit.name} 测试失败：${msg}`, 'bad');
    }
    const ids = (data.data || []).map(m => m.id).join(', ') || '无可用模型';
    toast(`✓ ${hit.name} 可用（${(data.data || []).length} 个模型）：${ids}`, 'ok');
    loadApiKeys();
  }catch(e){
    toast(`✗ 测试失败：${e.message}`, 'bad');
  }
}

async function rotateApiKey(kid){
  const hit = _apiKeys.find(x => x.id === kid);
  if (!confirm(`确定轮换 API Key「${hit ? hit.name : kid}」？轮换后旧密钥将立即失效，允许的模型/账号范围保持不变。`)) return;
  try{
    const r = await api('/admin/apikeys/' + encodeURIComponent(kid) + '/rotate', {method:'POST'});
    const newKey = r?.api_key?.key || '';
    if (newKey) {
      try { await navigator.clipboard.writeText(newKey); toast('已轮换并复制新密钥', 'ok'); }
      catch(_) { toast('已轮换密钥，请手动复制新值', 'ok'); }
    } else {
      toast('已轮换密钥', 'ok');
    }
    loadApiKeys();
  }catch(e){ toast('轮换失败：' + e.message, 'bad'); }
}

async function resetApiKeyUsage(kid){
  const hit = _apiKeys.find(x => x.id === kid);
  if (!confirm(`确定重置 API Key「${hit ? hit.name : kid}」的今日配额与限流计数？`)) return;
  try{
    await api('/admin/apikeys/' + encodeURIComponent(kid) + '/reset-usage', {method:'POST'});
    toast('已重置今日配额与 RPM 计数', 'ok');
    loadApiKeys();
  }catch(e){ toast('重置失败：' + e.message, 'bad'); }
}

async function deleteApiKey(kid){
  const hit = _apiKeys.find(x => x.id === kid);
  if (!confirm(`确定删除 API Key「${hit ? hit.name : kid}」？删除后使用该密钥的下游将立即失效。`)) return;
  try{
    await api('/admin/apikeys/' + encodeURIComponent(kid), {method:'DELETE'});
    toast('已删除 API Key', 'ok');
    loadApiKeys();
  }catch(e){ toast('删除失败：' + e.message, 'bad'); }
}

