let _chatAbort = null;

function renderPlaygroundKeySelect(){
  const sel = $('playApiKey');
  if (!sel) return;
  const prev = sel.value;
  const list = (typeof _apiKeys !== 'undefined' && Array.isArray(_apiKeys)) ? _apiKeys : [];
  const opts = ['<option value="">当前管理员主密钥</option>'];
  for (const k of list) {
    if (!k.enabled || k.expired) continue;
    const hint = (k.allowed_models && k.allowed_models.length) ? ` [${k.allowed_models.join(', ')}]` : '';
    opts.push(`<option value="${esc(k.key)}">${esc(k.name)}${esc(hint)}</option>`);
  }
  sel.innerHTML = opts.join('');
  if (prev && Array.from(sel.options).some(o => o.value === prev)) sel.value = prev;
}

function _playKey(){
  const sel = $('playApiKey');
  return (sel && sel.value) ? sel.value : KEY;
}

async function _playApi(path, opts){
  opts = opts || {};
  const headers = Object.assign({'Content-Type':'application/json'}, opts.headers || {});
  const tok = _playKey();
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const r = await fetch(path, Object.assign({}, opts, {headers}));
  const txt = await r.text();
  let data = null; try { data = JSON.parse(txt); } catch(_) {}
  if (!r.ok) {
    const msg = (data && (data.detail || (data.error && (data.error.message || data.error)))) || txt.slice(0, 200) || `HTTP ${r.status}`;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return data;
}

function stopChat(){
  if (_chatAbort) { _chatAbort.abort(); _chatAbort = null; }
}

async function runChat(){
  const btn = $('chatBtn'), stopBtn = $('chatStopBtn'), box = $('chatRes');
  const prompt = ($('chatPrompt')?.value || '').trim();
  if (!prompt) return toast('请输入对话内容', 'warn');
  if (_chatAbort) _chatAbort.abort();
  const ctrl = new AbortController();
  _chatAbort = ctrl;
  btn.disabled = true;
  if (stopBtn) stopBtn.style.display = '';
  box.className = 'result show';
  box.innerHTML = '<span class="spin"></span>正在建立流式对话连接…';
  const t0 = performance.now();
  let ttft = null;
  let full = '';
  try{
    const headers = {'Content-Type': 'application/json'};
    const tok = _playKey();
    if (tok) headers['Authorization'] = 'Bearer ' + tok;
    const res = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers,
      signal: ctrl.signal,
      body: JSON.stringify({model: 'muse-spark', stream: true, messages: [{role: 'user', content: prompt}]}),
    });
    if (!res.ok) {
      const txt = await res.text();
      throw new Error(`HTTP ${res.status}: ${txt.slice(0, 200)}`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    const pre = document.createElement('pre');
    pre.className = 'out';
    pre.style.whiteSpace = 'pre-wrap';
    const meta = document.createElement('div');
    meta.className = 'mono';
    meta.style.cssText = 'color:var(--muted);font-size:12px;margin-bottom:6px';
    box.replaceChildren(meta, pre);
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += decoder.decode(value, {stream: true});
      const lines = buf.split('\n');
      buf = lines.pop() || '';
      for (const rawLine of lines) {
        const line = rawLine.trim();
        if (!line.startsWith('data:')) continue;
        const payload = line.slice(5).trim();
        if (!payload || payload === '[DONE]') continue;
        let obj;
        try { obj = JSON.parse(payload); } catch(_) { continue; }
        if (obj.error) throw new Error(obj.error.message || JSON.stringify(obj.error));
        const delta = obj.choices?.[0]?.delta?.content || '';
        if (delta) {
          if (ttft === null) ttft = Math.round(performance.now() - t0);
          full += delta;
          pre.textContent = full;
          meta.textContent = `TTFT ${ttft}ms · ${((performance.now() - t0) / 1000).toFixed(1)}s`;
        }
      }
    }
    const total = ((performance.now() - t0) / 1000).toFixed(1);
    meta.textContent = `✓ 完成 · TTFT ${ttft ?? '—'}ms · 总耗时 ${total}s · ${full.length} 字符`;
  }catch(e){
    if (e.name === 'AbortError') {
      box.insertAdjacentHTML('afterbegin', '<b style="color:var(--warn)">已手动停止</b> ');
    } else {
      box.innerHTML = `<b style="color:var(--bad)">✗ 对话失败</b><pre class="out">${esc(e.message)}</pre>`;
    }
  }finally{
    if (_chatAbort === ctrl) _chatAbort = null;
    btn.disabled = false;
    if (stopBtn) stopBtn.style.display = 'none';
  }
}

/* ================= 在线测试 ================= */
async function runImage(){
  const btn = $('imgBtn'), box = $('imgRes');
  const prompt = $('imgPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.innerHTML = '<span class="spin"></span>正在提交图片任务，生成期间会持续查询状态…';
  const t0 = Date.now();
  try{
    let r = await _playApi('/v1/images/tasks', {method:'POST',
      body: JSON.stringify({model: $('imgModel')?.value || 'muse-image', prompt, size: $('imgSize').value, timeout:600})});
    const taskId = r.id;
    const deadline = Date.now() + 15 * 60 * 1000;
    let failures = 0;
    while (r.status !== 'completed') {
      if (Date.now() >= deadline) throw new Error('等待超过 15 分钟，请在任务记录查看结果，勿重复提交');
      if (r.status === 'failed') throw new Error(r.error || '图片生成失败');
      box.textContent = `任务 ${taskId} · ${r.status} · 已等待 ${Math.floor((Date.now()-t0)/1000)} 秒`;
      await new Promise(resolve => setTimeout(resolve, 3000));
      try {
        r = await _playApi('/v1/images/tasks/' + encodeURIComponent(taskId));
        failures = 0;
      } catch (e) {
        if (++failures >= 6) throw new Error('状态查询暂时失败，请在任务记录查看，勿重复提交');
      }
    }
    const it = (Array.isArray(r.data) && r.data[0]) || null;
    if (!it) throw new Error('任务已完成但未返回图片数据');
    box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
      <span class="mono" style="color:var(--muted);margin-left:10px">${((Date.now()-t0)/1000).toFixed(1)}s · ${fmtBytes(it.bytes)}</span>
      <img src="${esc(safeUrl(it.url))}" alt="">
      <pre class="out">${esc(JSON.stringify(r, null, 2))}</pre>`;
    loadMedia();
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">✗ 生成失败</b><pre class="out">${esc(e.message)}</pre>`;
  }finally{ btn.disabled = false; btn.textContent = '开始生成图片'; }
}

async function runVideo(){
  const btn = $('vidBtn'), box = $('vidRes');
  const prompt = $('vidPrompt').value.trim();
  if (!prompt) return toast('请输入提示词', 'warn');
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>生成中…';
  box.className = 'result show';
  box.innerHTML = '<span class="spin"></span>正在创建视频任务…';
  const t0 = Date.now();
  try{
    const t = await _playApi('/v1/videos', {method:'POST', body: JSON.stringify({
      model: $('vidModel')?.value || 'muse-video', prompt, duration: parseInt($('vidDur').value) || 5, size: $('vidSize').value})});
    const deadline = Date.now() + 20 * 60 * 1000;
    let failures = 0;
    while (true){
      if (Date.now() >= deadline) throw new Error('等待超过 20 分钟，请在任务记录查看结果，勿重复提交');
      let s;
      try{
        s = await _playApi('/v1/videos/' + encodeURIComponent(t.id));
        failures = 0;
      }catch(e){
        if (++failures >= 6) throw new Error('状态查询暂时失败，请在任务记录查看，勿重复提交');
        await new Promise(resolve => setTimeout(resolve, 4000));
        continue;
      }
      const el = ((Date.now()-t0)/1000).toFixed(0);
      if (s.status === 'succeeded' || s.status === 'completed'){
        const vurl = (s.result && s.result.url) || s.url || '';
        const vbytes = (s.result && s.result.bytes) || 0;
        box.innerHTML = `<b style="color:var(--ok)">✓ 生成成功</b>
          <span class="mono" style="color:var(--muted);margin-left:10px">${el}s · ${fmtBytes(vbytes)}</span>
          <video src="${esc(safeUrl(vurl))}" controls playsinline></video>
          <pre class="out">${esc(JSON.stringify(s, null, 2))}</pre>`;
        loadMedia(); loadTasks();
        break;
      }else if (s.status === 'failed'){
        box.innerHTML = `<b style="color:var(--bad)">✗ 生成失败</b><pre class="out">${esc(s.error||'')}</pre>`;
        break;
      }else{
        box.innerHTML = `<span class="spin"></span>任务 ${esc(s.status)} · 已等待 ${el}s（视频通常 60–120 秒）…`;
        await new Promise(resolve => setTimeout(resolve, 4000));
      }
    }
  }catch(e){
    box.innerHTML = `<b style="color:var(--bad)">✗ 生成失败</b><pre class="out">${esc(e.message)}</pre>`;
  }finally{
    btn.disabled = false; btn.textContent = '开始生成视频';
  }
}

