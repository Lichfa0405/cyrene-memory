(() => {
  window.addEventListener('hashchange', () => {
    if (location.hash) location.reload();
  });
  const fragment = location.hash.slice(1);
  if (fragment) {
    sessionStorage.setItem('cyrene-token', fragment);
    history.replaceState(null, '', location.pathname);
  }
  const token = sessionStorage.getItem('cyrene-token');
  const api = '/astrbot_plugin_cyrene_memory/';
  async function request(relative, method, body) {
    const response = await fetch(api + relative, {
      method,
      headers: {'Authorization': 'Bearer ' + (token || ''), 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    return data;
  }
  window.AstrBotPluginPage = {
    apiGet: (path, params) => request(path + '?' + new URLSearchParams(params), 'GET'),
    apiPost: (path, body) => request(path, 'POST', body)
  };
})();

// Standalone only. The legacy dashboard binds its tabs before DOMContentLoaded.
window.addEventListener('DOMContentLoaded', async () => {
  const {apiGet, apiPost} = window.AstrBotPluginPage;
  const status = () => apiGet('page/thinker_status');
  let config;
  try {
    config = await status();
  } catch {
    return; // Older servers and disabled installations have no thinker tab.
  }
  if (config?.enabled !== true) return;

  function element(parent, tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    parent.append(node);
    return node;
  }
  const tab = element(document.querySelector('.tabs'), 'button', '德谬歌', 'tab');
  tab.dataset.tab = 'thinker';
  const panel = element(document.querySelector('main'), 'div', null, 'panel');
  panel.id = 'panel-thinker';
  const root = panel.attachShadow({mode: 'open'});
  element(root, 'style', `
    * {box-sizing:border-box}
    .grid {display:grid;grid-template-columns:minmax(0,1fr) minmax(240px,30%);gap:16px;align-items:start}
    form, article, aside {background:var(--card);border:1px solid var(--border);border-radius:12px;padding:20px;min-width:0}
    article {margin-top:16px}
    .line {display:flex;align-items:center;gap:10px;flex-wrap:wrap;justify-content:space-between}
    h2,h3,p,blockquote {margin:0;overflow-wrap:anywhere;white-space:pre-wrap}
    h2 {font-size:17px;font-weight:600}
    h3 {font-size:13px;color:var(--accent);margin:16px 0 4px}
    p {line-height:1.8}
    .meta {font-size:12px;color:#b7adc9;overflow-wrap:anywhere}
    blockquote {border-left:2px solid #88709e;padding:5px 12px;margin:5px 0 12px;color:#d6cce3}
    button,select,textarea {font:inherit;color:inherit;border:1px solid #574766;background:var(--bg);border-radius:7px;padding:7px 12px;max-width:100%}
    button,select {cursor:pointer}
    button:hover:enabled,select:hover,.entry.selected {border-color:var(--accent)}
    :focus-visible {outline:2px solid var(--accent);outline-offset:2px}
    button:disabled {cursor:default;opacity:.5}
    button.primary {background:var(--accent);color:#241a31;font-weight:600;padding:8px 20px}
    textarea {width:100%;display:block;margin:14px 0;resize:vertical;min-height:90px}
    .entry {width:100%;display:block;text-align:left;margin:10px 0;background:#191421}
    .entry span {display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .entry.selected {background:#30253e}
    .note {margin-top:10px;color:#efc792}
    .note:empty {display:none}
    @media (max-width:760px){.grid {grid-template-columns:minmax(0,1fr)} form,article,aside {padding:14px}}
  `);
  const grid = element(root, 'div', null, 'grid');
  const left = element(grid, 'section');
  const form = element(left, 'form');
  const heading = element(form, 'div', null, 'line');
  element(heading, 'h2', '德谬歌 · 手动思考');
  element(heading, 'span', config.model, 'meta');
  element(form, 'p', '只读所选材料，结果单独归档。不会修改记忆或执行任务。', 'meta');
  const probe = element(heading, 'button', '测试连接');
  probe.type = 'button';
  if (config.fallback) element(form, 'p', '已允许备用模型 · ' + config.fallback, 'note');
  const question = element(form, 'textarea');
  question.placeholder = '例如，上次为什么改方案？后来有上线的记录吗？';
  question.setAttribute('aria-label', '思考问题');
  question.required = true;
  question.maxLength = 1000;
  const options = element(form, 'details');
  element(options, 'summary', '调整思考提示词');
  element(options, 'p', '本页临时调整。刷新后恢复服务配置，原文核验规则保持不变。', 'meta');
  const prompt = element(options, 'textarea');
  prompt.value = config.system_prompt || '';
  prompt.maxLength = 2000;
  prompt.setAttribute('aria-label', '思考提示词');
  const controls = element(form, 'div', null, 'line');
  const scope = element(controls, 'select');
  scope.setAttribute('aria-label', '材料范围');
  for (const id of config.scopes) element(scope, 'option', id).value = id;
  if (!scope.length) element(scope, 'option', '暂无可用材料').value = '';
  const submit = element(controls, 'button', '开始思考', 'primary');
  const note = element(form, 'p', '', 'note');
  note.setAttribute('role', 'status');
  const result = element(left, 'article');
  result.setAttribute('aria-label', '思考结果');
  const sidebar = element(grid, 'aside');
  const historyBar = element(sidebar, 'div', null, 'line');
  element(historyBar, 'h2', '思考档案');
  const refresh = element(historyBar, 'button', '刷新');
  const entries = element(sidebar, 'div');
  const pages = element(sidebar, 'div', null, 'line');
  const prev = element(pages, 'button', '上一页');
  const pageLabel = element(pages, 'span', '', 'meta');
  const next = element(pages, 'button', '下一页');

  const labels = new Map(Object.entries({
    accepted:'已受理', running:'思考中', completed:'已完成', insufficient:'依据不足',
    interrupted:'已中断', failed:'失败', timed_out:'已超时'
  }));
  const label = run => labels.get(run.status) || '状态未知';
  const pending = run => ['accepted','running'].includes(run?.status);
  const date = run => new Date(run.created_at).toLocaleString('zh-CN', {hour12:false});
  let selected = '', page = 1, timer, revision = 0, sending = false;
  let retry = null;

  function buttonState() {
    probe.disabled = sending || config.busy;
    submit.disabled = sending || config.busy || !scope.value || !question.value.trim();
    submit.textContent = sending ? '提交中…' : config.busy ? '正在处理' : '开始思考';
  }
  function detail(run) {
    result.replaceChildren();
    if (!run) {
      element(result, 'p', '提交问题后，可在这里查看结论和原文依据。', 'meta');
      return;
    }
    element(result, 'h2', run.question);
    const elapsed = run.elapsed_ms == null ? '' : ' · ' + (run.elapsed_ms / 1000).toFixed(2) + ' 秒';
    element(result, 'p', [label(run), date(run), run.model, run.scope_id].join(' · ') + elapsed, 'meta');
    element(result, 'p', '运行编号 ' + run.run_id, 'meta');
    if (run.degraded) element(result, 'p', '主模型暂不可用，已尝试备用模型 · ' + run.actual_model, 'note');
    for (const a of run.attempts || []) {
      const line = [a.alias, a.provider_model || a.model];
      if (a.http_status) line.push('HTTP ' + a.http_status);
      if (a.finish_reason) line.push(a.finish_reason);
      if (a.elapsed_ms != null) line.push(a.elapsed_ms + ' ms');
      if (a.retry_after != null) line.push('建议等待 ' + a.retry_after + ' 秒');
      const u = a.usage;
      line.push(u ? '输入 ' + (u.prompt_tokens ?? '未知') + ' / 输出 ' + (u.completion_tokens ?? '未知') + ' tokens' : '用量未知');
      if (a.estimated_cost) line.push('估算 ' + a.estimated_cost.amount + ' ' + a.estimated_cost.currency);
      element(result, 'p', line.join(' · '), 'meta');
    }
    if (pending(run)) element(result, 'p', '可以继续聊天，稍后再查看这份档案。');
    for (const [title, value] of [['结论',run.conclusion],['依据',run.reason],['待确认',run.unknown],['未完成原因',run.error]]) {
      if (!value) continue;
      element(result, 'h3', title);
      element(result, 'p', value);
    }
    if (run.sources?.length) {
      element(result, 'h3', '原文引用');
      for (const source of run.sources) {
        element(result, 'p', source.ref, 'meta');
        element(result, 'blockquote', source.quote);
      }
    }
  }
  async function load() {
    clearTimeout(timer);
    const rev = ++revision;
    try {
      const current = await status();
      if (rev !== revision) return;
      if (!current.enabled) {
        tab.hidden = true;
        if (panel.classList.contains('active')) document.querySelector('.tabs .tab').click();
        panel.remove();
        return;
      }
      config = current;
      buttonState();
      const list = await apiGet('page/thinker_runs', {page});
      if (rev !== revision) return;
      if (!selected) selected = list.runs[0]?.run_id || '';
      entries.replaceChildren();
      if (!list.runs.length) element(entries, 'p', '暂无记录', 'meta');
      for (const run of list.runs) {
        const item = element(entries, 'button', null, 'entry');
        item.classList.toggle('selected', run.run_id === selected);
        element(item, 'span', run.question);
        element(item, 'span', label(run) + ' · ' + date(run), 'meta');
        item.onclick = () => { selected = run.run_id; load(); };
      }
      prev.disabled = page <= 1;
      next.disabled = !list.has_more;
      pageLabel.textContent = '第 ' + page + ' 页';
      const run = selected ? await apiGet('page/thinker_result', {run_id:selected}) : null;
      if (rev !== revision) return;
      detail(run);
      if (panel.classList.contains('active') && (current.busy || pending(run) || list.runs.some(pending))) {
        timer = setTimeout(load, 1600);
      }
    } catch {
      if (rev === revision) {
        result.replaceChildren();
        element(result, 'p', '档案加载失败，请刷新重试。', 'note');
      }
    }
  }
  probe.onclick = async () => {
    if (probe.disabled || !confirm('向主模型发送固定短句，仅测试连接，不读取记忆。可能产生 API 费用，继续吗？')) return;
    sending = true;
    buttonState();
    try {
      const ticket = await apiPost('page/thinker_probe', {request_id:crypto.randomUUID().replaceAll('-', '')});
      selected = ticket.run_id;
      page = 1;
      note.textContent = '已提交连接测试';
      config.busy = true;
    } catch {
      note.textContent = '连接测试提交未确认，请先查看档案。';
    } finally {
      sending = false;
      buttonState();
      load();
    }
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    sending = true;
    buttonState();
    note.textContent = '';
    try {
      const text = question.value.trim();
      if (retry?.question !== text || retry.scope_id !== scope.value || retry.system_prompt !== prompt.value) {
        retry = {system_prompt:prompt.value, question:text, scope_id:scope.value, request_id:crypto.randomUUID().replaceAll('-', '')};
      }
      const accepted = await apiPost('page/thinker_submit', retry);
      selected = accepted.run_id;
      note.textContent = '已受理 · ' + selected;
      retry = null;
      config.busy = pending(accepted);
      page = 1;
    } catch {
      note.textContent = '未确认提交结果，请先查看档案。重试相同问题将沿用请求编号。';
    } finally {
      sending = false;
      buttonState();
      load();
    }
  };
  question.oninput = scope.onchange = buttonState;
  refresh.onclick = load;
  prev.onclick = () => { if (page <= 1) return; page--; selected = ''; load(); };
  next.onclick = () => { next.disabled = true; page++; selected = ''; load(); };
  tab.onclick = () => {
    document.querySelectorAll('.tabs .tab.active,.panel.active').forEach(node => node.classList.remove('active'));
    tab.classList.add('active');
    panel.classList.add('active');
    load();
  };
  buttonState();
});
