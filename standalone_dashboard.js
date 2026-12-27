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
    button,select,textarea,input[type="datetime-local"],input[type="number"],input[type="text"] {font:inherit;color:inherit;border:1px solid #574766;background:var(--bg);border-radius:7px;padding:7px 12px;max-width:100%}
    .schedule summary {cursor:pointer;color:var(--accent);margin-top:10px}
    .schedule form {padding:0;border:none}
    .schedule p {margin-top:4px}
    .schedule .fields input {color-scheme:dark}
    .schedule .trace-row {margin-top:10px}
    button,select {cursor:pointer}
    button:hover:enabled,select:hover,.entry.selected {border-color:var(--accent)}
    :focus-visible {outline:2px solid var(--accent);outline-offset:2px}
    button:disabled {cursor:default;opacity:.5}
    button.primary {background:var(--accent);color:#241a31;font-weight:600;padding:8px 20px}
    textarea {width:100%;display:block;margin:14px 0;resize:vertical;min-height:90px}
    fieldset {border:1px solid var(--border);border-radius:8px;margin:12px 0;padding:12px;min-width:0}
    fieldset legend {padding:0 5px;font-size:12px;color:var(--accent)}
    .fields {display:grid;gap:9px;grid-template-columns:repeat(2,minmax(0,1fr));margin-top:8px}
    .fields label {display:grid;gap:4px;min-width:0;font-size:12px}
    .fields select,.fields input {min-width:0;width:100%;font-size:12px}
    .source-list {display:flex;flex-wrap:wrap;gap:6px 14px;margin-bottom:5px}
    .source-list label {display:flex;align-items:center;gap:4px;font-size:12px}
    .source-list input {accent-color:var(--accent)}
    .range-hint {margin-top:8px}
    .trace-row {border-top:1px solid var(--border);padding:8px 0}
    .trace-row p {font-size:12px}
    details.evidence {border:1px solid var(--border);padding:8px 10px;border-radius:8px;margin:6px 0}
    details.evidence summary {cursor:pointer;font-size:12px;overflow-wrap:anywhere;line-height:1.6}
    details.evidence blockquote {margin-bottom:4px}
    .entry {width:100%;display:block;text-align:left;margin:10px 0;background:#191421}
    .entry span {display:block;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .entry.selected {background:#30253e}
    .note {margin-top:10px;color:#efc792}
    .note:empty {display:none}
    [hidden] {display:none!important}
    .job-group {margin-top:12px}
    .job-group h3 {margin:0 0 5px}
    .job-group .entry {margin:5px 0}
    .job-detail {border-top:1px solid var(--border);margin-top:14px;padding-top:12px}
    .job-actions {justify-content:flex-start;margin-top:10px}
    .job-detail p {margin-top:4px}
    .job-control {display:flex;align-items:center;gap:5px;font-size:12px}
    .job-control select {max-width:130px}
    @media (max-width:760px){.grid {grid-template-columns:minmax(0,1fr)} form,article,aside {padding:14px}}
    @media (max-width:450px){.fields {grid-template-columns:minmax(0,1fr)}}
  `);
  const grid = element(root, 'div', null, 'grid');
  const left = element(grid, 'section');
  const form = element(left, 'form');
  const heading = element(form, 'div', null, 'line');
  const formTitle = element(heading, 'h2', '德谬歌 · 手动思考');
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
  const bounds = element(form, 'fieldset');
  element(bounds, 'legend', '检索范围（仅在授权内缩小）');
  const sourceList = element(bounds, 'div', null, 'source-list');
  sourceList.setAttribute('role', 'group');
  sourceList.setAttribute('aria-label', '来源');
  const fields = element(bounds, 'div', null, 'fields');
  function field(title, tag, type) {
    const wrap = element(fields, 'label');
    element(wrap, 'span', title);
    const node = element(wrap, tag);
    if (type) node.type = type;
    return node;
  }
  const project = field('授权项目', 'select');
  const since = field('起始时间', 'input', 'datetime-local');
  const until = field('截止时间', 'input', 'datetime-local');
  since.step = until.step = '1';
  const rangeHint = element(bounds, 'p', '', 'meta range-hint');
  const limitHint = element(bounds, 'p', '', 'meta range-hint');
  const filterHint = element(bounds, 'p', '', 'note');
  filterHint.setAttribute('role', 'status');
  const sourceNames = new Map(Object.entries({
    event:'原始事件', l0:'L0 画像', l1:'L1 工作记忆', l2:'L2 长期经历',
    task:'当前任务', relationship:'关系状态'
  }));
  let chosenScope = null;
  function optionFor(id) {
    return config.scope_options && Object.hasOwn(config.scope_options, id) ? config.scope_options[id] : null;
  }
  function epochLabel(seconds) {
    if (typeof seconds !== 'number') return '未指定';
    const value = new Date(seconds * 1000);
    return Number.isFinite(value.getTime()) ? value.toLocaleString('zh-CN', {hour12:false}) : '未指定';
  }
  function setupScope() {
    chosenScope = optionFor(scope.value);
    bounds.hidden = !chosenScope;
    since.value = until.value = '';
    sourceList.replaceChildren();
    project.replaceChildren();
    filterHint.textContent = '';
    if (!chosenScope) return;
    for (const key of chosenScope.sources || []) {
      if (!sourceNames.has(key)) continue;
      const label = element(sourceList, 'label');
      const box = element(label, 'input');
      box.type = 'checkbox';
      box.value = key;
      box.checked = true;
      element(label, 'span', sourceNames.get(key));
    }
    element(project, 'option', '全部已授权项目').value = '';
    for (const id of chosenScope.projects || []) {
      if (typeof id === 'string') element(project, 'option', id).value = id;
    }
    rangeHint.textContent = '授权时间（本地时间）：' + epochLabel(chosenScope.since) + ' ～ ' + epochLabel(chosenScope.until) +
      '。留空沿用授权边界。';
    project.disabled = project.options.length <= 1;
    const limits = config.limits;
    limitHint.textContent = limits ? '上限：追加 ' + limits.max_rounds + ' 轮 · ' + limits.max_items +
      ' 条材料 · ' + limits.max_chars + ' 字符' : '';
  }
  function scopeFingerprint(value) {
    return value ? JSON.stringify({
      sources:[...(value.sources || [])].sort(), projects:[...(value.projects || [])].sort(),
      since:value.since, until:value.until
    }) : '';
  }
  function filters() {
    const current = optionFor(scope.value);
    if (scopeFingerprint(current) !== scopeFingerprint(chosenScope)) {
      bounds.hidden = false;
      filterHint.textContent = '材料授权已变化，请刷新页面后重新选择。';
      return null;
    }
    if (!chosenScope) return {};
    if (!current || !Array.isArray(current.sources)) {
      filterHint.textContent = '材料授权已变化，请刷新页面后重新选择。';
      return null;
    }
    const sources = Array.from(sourceList.querySelectorAll('input:checked'), n => n.value);
    const start = since.value ? new Date(since.value).getTime() / 1000 : current.since;
    const end = until.value ? new Date(until.value).getTime() / 1000 : current.until;
    if (!sources.length || sources.some(key => !current.sources.includes(key))) {
      filterHint.textContent = '请至少选择一种仍获授权的来源。';
      return null;
    }
    if (!Number.isFinite(start) || !Number.isFinite(end) || start < current.since || end > current.until || start > end) {
      filterHint.textContent = '起止时间必须位于授权范围内且先后顺序正确。';
      return null;
    }
    if (project.value && !(current.projects || []).includes(project.value)) {
      filterHint.textContent = '所选项目不再授权，请刷新页面后重新选择。';
      return null;
    }
    filterHint.textContent = '';
    const result = {sources};
    if (project.value) result.project = project.value;
    if (since.value) result.since = start;
    if (until.value) result.until = end;
    return result;
  }
  setupScope();
  const actionRow = element(form, 'div', null, 'line');
  const submit = element(actionRow, 'button', '开始思考', 'primary');
  const stop = element(actionRow, 'button', '停止思考');
  stop.type = 'button';
  stop.hidden = !Object.hasOwn(config, 'active_run_id') && !config.scope_options;
  const priorityControl = element(actionRow, 'label', null, 'job-control');
  priorityControl.hidden = true;
  element(priorityControl, 'span', '优先级');
  const priority = element(priorityControl, 'select');
  priority.setAttribute('aria-label', '作业优先级');
  element(priority, 'option', '普通').value = '0';
  element(priority, 'option', '人工加急').value = '1';
  const note = element(form, 'p', '', 'note');
  note.setAttribute('role', 'status');
  const reflection = element(left, 'article');
  reflection.setAttribute('aria-label', '批次反思');
  element(reflection, 'h2', '批次反思');
  element(reflection, 'p', '只分析所选的已授权批次。反思结果仅候选，不会写入记忆。', 'meta');
  const batchRow = element(reflection, 'div', null, 'line job-actions');
  const batch = element(batchRow, 'select');
  batch.setAttribute('aria-label', '已授权批次');
  const reflect = element(batchRow, 'button', '提交反思');
  const reflectionNote = element(reflection, 'p', '', 'note');
  reflectionNote.setAttribute('role', 'status');
  const schedules = element(left, 'article', null, 'schedule');
  schedules.hidden = true;
  schedules.setAttribute('aria-label', '唤醒计划');
  const planHeader = element(schedules, 'div', null, 'line');
  element(planHeader, 'h2', '唤醒计划');
  const refreshPlans = element(planHeader, 'button', '刷新计划');
  const planStatus = element(schedules, 'p', '', 'meta');
  const planNote = element(schedules, 'p', '', 'note');
  planNote.setAttribute('role', 'status');
  const planContent = element(schedules, 'section');
  planContent.hidden = true;
  const editor = element(planContent, 'details');
  element(editor, 'summary', '用上方问题创建计划');
  const planForm = element(editor, 'form');
  element(planForm, 'p', '沿用上方的问题、提示词和检索范围，按普通优先级排队。关闭页面后计划仍会生效，调用模型可能产生费用。', 'meta');
  const planFields = element(planForm, 'div', null, 'fields');
  function planField(title, type) {
    const wrap = element(planFields, 'label');
    element(wrap, 'span', title);
    const node = element(wrap, type ? 'input' : 'select');
    if (type) node.type = type;
    node.required = true;
    return node;
  }
  const kinds = new Map([['once','单次'], ['interval','固定间隔'], ['nightly','夜间反思']]);
  const kind = planField('唤醒方式');
  for (const [key, title] of kinds) element(kind, 'option', title).value = key;
  const due = planField('首次唤醒（本地时间）', 'datetime-local');
  const minutes = planField('间隔（分钟）', 'number');
  minutes.min = '1';
  minutes.max = '43200';
  minutes.value = '60';
  const repeats = planField('最多检查次数（含跳过）', 'number');
  repeats.min = '1';
  repeats.max = '100';
  repeats.value = '7';
  const reason = planField('唤醒原因', 'text');
  reason.maxLength = 240;
  reason.parentElement.style.gridColumn = '1 / -1';
  const planPreview = element(planForm, 'p', '', 'meta');
  const planCreate = element(element(planForm, 'div', null, 'line job-actions'), 'button', '创建计划', 'primary');
  const planList = element(planContent, 'div');
  const planLog = element(planContent, 'details');
  element(planLog, 'summary', '最近唤醒记录');
  const planHistory = element(planLog, 'div');
  const jobPanel = element(left, 'article');
  jobPanel.hidden = true;
  jobPanel.setAttribute('aria-label', '后台作业');
  const jobHeader = element(jobPanel, 'div', null, 'line');
  element(jobHeader, 'h2', '后台作业');
  const jobRefresh = element(jobHeader, 'button', '刷新作业');
  const jobStatus = element(jobPanel, 'p', '', 'meta');
  const jobList = element(jobPanel, 'div');
  const jobPages = element(jobPanel, 'div', null, 'line');
  const jobPrev = element(jobPages, 'button', '上一页作业');
  const jobPageLabel = element(jobPages, 'span', '', 'meta');
  const jobNext = element(jobPages, 'button', '下一页作业');
  const jobDetail = element(jobPanel, 'section', null, 'job-detail');
  const jobNote = element(jobPanel, 'p', '', 'note');
  jobNote.setAttribute('role', 'status');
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
    interrupted:'已中断', failed:'失败', timed_out:'已超时', cancelled:'已停止', canceled:'已停止'
  }));
  const label = run => labels.get(run.status) || '状态未知';
  const pending = run => ['accepted','running'].includes(run?.status);
  const date = run => new Date(run.created_at).toLocaleString('zh-CN', {hour12:false});
  let selected = '', page = 1, timer, revision = 0, sending = false;
  let retry = null;
  let stopping = false, stoppedRun = '';
  let activeCandidate = '', activeStatus = '';
  let displayedRun = '';
  let jobPage = 1, selectedJob = '', jobBusy = false, jobHealthy = false;
  let jobsPending = false;
  let planBusy = false, planRevision = 0, planRetry = null;
  const jobsEnabled = () => config.jobs_enabled === true;
  const jobLabels = new Map(Object.entries({
    queued:'排队中', running:'执行中', cancelling:'正在取消', review:'结果待确认',
    interrupted:'已中断', completed:'已完成', insufficient:'依据不足',
    failed:'失败', timed_out:'已超时', cancelled:'已取消'
  }));
  const jobLabel = job => jobLabels.get(job?.status) || '状态未知';
  const jobPending = job => ['queued','running','cancelling'].includes(job?.status);
  const jobDate = value => {
    if (value == null) return '—';
    const d = new Date(typeof value === 'number' ? value * 1000 : value);
    return Number.isFinite(d.getTime()) ? d.toLocaleString('zh-CN', {hour12:false}) : '—';
  };
  let reflecting = false, batchSignature = '';
  function updateBatches() {
    const batches = Array.isArray(config.reflection_batches) ? config.reflection_batches : [];
    reflection.hidden = !jobsEnabled() || !batches.length;
    const signature = JSON.stringify(batches);
    if (batchSignature === signature) return;
    batchSignature = signature;
    const previous = batch.value;
    batch.replaceChildren();
    element(batch, 'option', '请选择批次').value = '';
    for (const item of batches) {
      element(batch, 'option', item.project + ' · ' + item.batch_id + ' · ' + item.count + ' 条').value = item.batch_id;
    }
    if (batches.some(item => item.batch_id === previous)) batch.value = previous;
  }
  batch.onchange = buttonState;
  reflect.onclick = async () => {
    const batch_id = batch.value;
    if (reflect.disabled || reflection.hidden || !config.reflection_batches?.some(item => item.batch_id === batch_id)) return;
    if (!confirm('提交批次「' + batch_id + '」进行反思？可能产生模型费用。')) return;
    reflecting = true;
    buttonState();
    reflectionNote.textContent = '正在提交反思…';
    try {
      const ticket = await apiPost('page/thinker_reflect', {batch_id});
      selectedJob = ticket.job_id;
      jobPage = 1;
      batch.value = '';
      reflectionNote.textContent = '反思作业已受理 · ' + selectedJob + '，请查看作业状态。';
    } catch {
      reflectionNote.textContent = '提交结果未确认，请先查看作业列表。不会自动重试。';
    } finally {
      reflecting = false;
      buttonState();
      load();
    }
  };
  updateBatches();
  function jobMode() {
    jobPanel.hidden = priorityControl.hidden = !jobsEnabled();
    schedules.hidden = !jobsEnabled();
    formTitle.textContent = jobsEnabled() ? '德谬歌 · 提交思考作业' : '德谬歌 · 手动思考';
    stop.hidden = jobsEnabled() || (!Object.hasOwn(config, 'active_run_id') && !config.scope_options);
  }
  jobMode();
  const authScopes = () => Array.isArray(config.scopes) ? config.scopes : [];
  const stoppable = () => {
    const id = config.active_run_id || activeCandidate;
    const state = config.active_run_status || (id === activeCandidate ? activeStatus : '');
    return config.busy && id && !['completed','insufficient','failed','timed_out','interrupted','cancelled','canceled'].includes(state) ? id : '';
  };

  function buttonState() {
    jobMode();
    batch.disabled = reflecting;
    reflect.disabled = reflecting || reflection.hidden || !jobHealthy || !batch.value;
    probe.disabled = sending || stopping || (jobsEnabled() ? !jobHealthy : config.busy);
    stop.disabled = sending || stopping || !stoppable() || stoppedRun === stoppable();
    submit.disabled = sending || stopping || (jobsEnabled() ? !jobHealthy : config.busy) || !authScopes().includes(scope.value) || !question.value.trim() || filters() === null;
    planCreate.disabled = planBusy || planContent.hidden || !jobsEnabled() || submit.disabled;
    scope.disabled = priority.disabled = sending;
    stop.textContent = stopping ? '正在请求停止…' : '停止思考';
    submit.textContent = sending ? '提交中…' : jobsEnabled() ? '加入后台作业' : config.busy ? '正在处理' : '开始思考';
  }
  function detail(run) {
    const expanded = displayedRun === run?.run_id ? new Set(Array.from(
      result.querySelectorAll('details.evidence[open]'), node => node.dataset.evidenceId
    )) : new Set();
    displayedRun = run?.run_id || '';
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
    if (run.usage_complete !== undefined || run.cost_complete !== undefined) {
      element(result, 'h3', '本次思考总用量');
      const u = run.usage || run.known_usage;
      element(result, 'p', (run.usage_complete === true ? '全部已知' : '部分已知／总量未确认') +
        ' · 输入 ' + (u?.prompt_tokens ?? '未知') + ' / 输出 ' + (u?.completion_tokens ?? '未知') +
        ' / 合计 ' + (u?.total_tokens ?? '未知') + ' tokens', 'meta');
      const cost = run.estimated_cost_total;
      const costs = Object.entries(run.estimated_costs || {}).filter(([currency, amount]) =>
        /^[A-Z]{3}$/.test(currency) && typeof amount === 'string' && /^[0-9]+(?:\.[0-9]+)?$/.test(amount));
      element(result, 'p', cost ? '估算总费用 ' + cost.amount + ' ' + cost.currency :
        costs.length ? (run.cost_complete ? '分币种估算 ' : '仅已知估算 ') + costs.map(([c,a]) => a + ' ' + c).join(' · ') :
        '总费用未知', 'meta');
    }
    const actual = run.actual_scope;
    if (actual && typeof actual === 'object') {
      element(result, 'h3', '实际查询范围');
      const names = Array.isArray(actual.sources) ? actual.sources.map(s => sourceNames.get(s) || s) : [];
      const projects = Array.isArray(actual.projects) ? actual.projects.filter(p => typeof p === 'string').join(' / ') : '';
      element(result, 'p', [names.join(' / '), actual.project || projects || '授权内', epochLabel(actual.since) + ' ～ ' + epochLabel(actual.until)].filter(Boolean).join(' · '), 'meta');
    }
    if (Array.isArray(run.retrieval_log)) {
      element(result, 'h3', '检索过程');
      if (!run.retrieval_log.length) element(result, 'p', '暂无检索记录', 'meta');
      for (const entry of run.retrieval_log) {
        const trace = element(result, 'div', null, 'trace-row');
        element(trace, 'p', (entry.round === 0 ? '初始检索' : '追加第 ' + (entry.round ?? '未知') + ' 轮') +
          ' · 命中 ' + (entry.matched ?? '未知') + ' 条 · 新增 ' + (entry.added ?? '未知') + ' 条', 'meta');
        const query = entry.query;
        if (query && typeof query === 'object' && Object.keys(query).length) {
          // Display only recognized query fields; never render arbitrary markup or server internals.
          const labels = {keyword:'关键词', keywords:'关键词', source:'来源', sources:'来源',
            source_id:'编号', source_ids:'编号', refs:'编号', related_to:'原文回查', from_ref:'原文回查',
            since:'起始', until:'截止', project:'项目'};
          for (const [key, title] of Object.entries(labels)) {
            const value = query[key];
            if (value == null) continue;
            const shown = Array.isArray(value) && value.every(v => typeof v === 'string') ? value.join(' / ') :
              typeof value === 'string' || typeof value === 'number' ? String(value) : '';
            if (shown) element(trace, 'p', title + '：' + shown, 'meta');
          }
        }
      }
      if (run.additional_rounds != null || run.evidence_chars != null) {
        element(result, 'p', '追加轮数 ' + (run.additional_rounds ?? '未知') + ' · 证据字符 ' +
          (run.evidence_chars ?? '未知'), 'meta');
      }
      const stopReasons = new Map(Object.entries({
        final:'已完成结论', model_uncertain:'证据不足', no_new_evidence:'无新增证据',
        duplicate_query:'重复查询', round_limit:'检索轮数达到上限', evidence_budget:'材料预算达到上限',
        timeout:'超时', cancelled:'已停止'
      }));
      if (run.stop_reason) element(result, 'p', '检索结束：' + (stopReasons.get(run.stop_reason) || run.stop_reason), 'meta');
    }
    if (pending(run)) element(result, 'p', '可以继续聊天，稍后再查看这份档案。');
    if (run.reflection) {
      const info = run.reflection;
      const explanations = new Map([
        ['explicit_counter', '模型列出了反证'],
        ['needs_interpretation', '结论需要结合原文判断，请检查说话人、否定词和转述'],
        ['later_user_context', '后面还有用户发言，请核对是否改变决定'],
        ['intent_uncertain', '原话可能是建议、条件或疑问'],
        ['execution_unverified', '涉及执行结果，请核对实际回执']
      ]);
      const hold = info.claims?.some(c => c.counter?.length) ? '暂缓（有反证）' : '暂缓（需核对）';
      const review = new Map([['pending','待审核'], ['hold',hold], ['not_applicable','不适用']]);
      const kinds = new Map([['decision','决定'], ['reversal','决定变更'], ['user_report','用户自述'], ['suggestion','建议'], ['hypothesis','假设']]);
      const outcomes = new Map([['proposed','提出候选'], ['unknown','无法判断'], ['no_change','无变化']]);
      element(result, 'h3', '批次反思 · ' + (outcomes.get(info.outcome) || '结果未知'));
      element(result, 'p', '仅候选，未写入记忆。', 'note');
      element(result, 'p', info.project + ' · ' + info.batch_id + ' · 审核状态：' + (review.get(info.review_status) || info.review_status || '未知'), 'meta');
      if (info.reason) element(result, 'p', '模型说明（未核实） · ' + info.reason);
      for (const claim of info.claims || []) {
        const row = element(result, 'section', null, 'trace-row');
        element(row, 'h3', '候选 · ' + (kinds.get(claim.kind) || claim.kind));
        element(row, 'p', claim.statement);
        const state = claim.review_status === 'hold' && !claim.counter?.length ? '暂缓（需核对）' : review.get(claim.review_status);
        element(row, 'p', claim.claim_id + ' · 审核状态：' + (state || '未知'), 'meta');
        if (!claim.review) element(row, 'p', '旧档案未做原文对照检查', 'meta');
        for (const flag of claim.review?.flags || []) {
          element(row, 'p', (explanations.get(flag.code) || '需人工复核') + ' · ' + flag.refs.join('、'), 'note');
        }
        for (const [title, sources] of [['支持证据', claim.support], ['反证', claim.counter]]) {
          for (const source of sources || []) {
            element(row, 'p', title + ' · ' + source.ref, 'meta');
            element(row, 'blockquote', source.quote);
          }
        }
      }
    }
    if (run.conclusion && !run.reflection) element(result, 'p', '下列结论与建议为模型分析，不等同于原始记录或已核实事实。', 'meta');
    for (const [title, value] of [['结论',run.conclusion],['依据',run.reason],['待确认',run.unknown],['未完成原因',run.error]]) {
      if (!value || run.reflection) continue;
      element(result, 'h3', title);
      element(result, 'p', value);
    }
    for (const [title, values] of [['发现的冲突',run.conflicts],['建议',run.advice],['待验证假设',run.hypotheses]]) {
      if (typeof values === 'string' && values) {
        element(result, 'h3', title);
        element(result, 'p', values);
      } else if (Array.isArray(values) && values.length) {
        const lines = values.flatMap(value => typeof value === 'string' ? [value] : []);
        if (lines.length) {
          element(result, 'h3', title);
          for (const line of lines) element(result, 'p', line);
        }
      }
    }
    const cited = Array.isArray(run.sources) ? run.sources : [];
    const used = new Set(cited.map(source => source.ref));
    const evidence = Array.isArray(run.evidence) ? run.evidence.filter(source => !used.has(source.ref)) : [];
    function showEvidence(title, rows, prefix) {
      if (!rows.length) return;
      element(result, 'h3', title);
      for (const source of rows) {
        const item = element(result, 'details', null, 'evidence');
        item.dataset.evidenceId = prefix + ':' + source.ref;
        item.open = expanded.has(item.dataset.evidenceId);
        const kind = sourceNames.get(source.kind) || (typeof source.kind === 'string' ? source.kind : '');
        const evidenceTypes = {raw_record:'原始记录', current_task_snapshot:'当前任务快照',
          stored_profile:'既有画像', stored_working_memory:'既有工作记忆',
          stored_summary:'既有总结', stored_relationship:'既有关系状态'};
        const type = Object.hasOwn(evidenceTypes, source.evidence_type) ? evidenceTypes[source.evidence_type] : '';
        element(item, 'summary', [source.ref, kind, type, '展开原文或摘要'].filter(Boolean).join(' · '));
        if (run.reflection) element(item, 'p', (source.role === 'user' ? '用户' : '助手') + ' · ' + jobDate(source.created_at), 'meta');
        element(item, 'blockquote', source.quote);
      }
    }
    showEvidence(run.reflection ? '已核对引文，含义待审核' : '已核验引用', cited, 'cite');
    showEvidence('其他已读取材料（未引用）', evidence, 'read');
  }
  const planStates = new Map(Object.entries({
    active:'已启用', paused:'已暂停', completed:'已结束', cancelled:'已取消',
    proposed:'待批准', rejected:'已拒绝', blocked:'已阻止'
  }));
  const planEvents = new Map(Object.entries({
    created:'创建计划', queued:'已加入后台作业', unchanged:'材料无变化，跳过',
    empty:'无可用材料，跳过', blocked:'请核对授权、配置或上次作业状态', proposed:'提出计划',
    paused:'暂停计划', resumed:'恢复计划', cancelled:'取消计划', approved:'批准计划',
    rejected:'拒绝计划', skipped_active:'前次作业尚未结束，跳过', evidence_error:'未能核对材料'
  }));
  function wakeTime(seconds) {
    const d = new Date(seconds * 1000);
    if (!Number.isFinite(seconds) || !Number.isFinite(d.getTime())) return '未指定';
    return epochLabel(seconds) + ' 本地 · ' + d.toISOString().slice(0,19).replace('T',' ') + ' UTC';
  }
  function previewPlan() {
    minutes.parentElement.hidden = minutes.disabled = kind.value !== 'interval';
    repeats.parentElement.hidden = repeats.disabled = kind.value === 'once';
    const hint = kind.value === 'nightly' ? '每 24 小时检查一次，无新增材料时跳过。' : '';
    planPreview.textContent = hint + (due.value ? wakeTime(Date.parse(due.value) / 1000) : '');
  }
  kind.onchange = due.oninput = previewPlan;
  previewPlan();

  function jobLink(parent, id, label = '查看作业') {
    if (typeof id !== 'string' || !/^[0-9a-f]{32}$/.test(id)) return;
    const link = element(parent, 'button', label);
    link.onclick = async () => {
      selectedJob = id;
      await load();
      if (selectedJob === id) {
        jobDetail.tabIndex = -1;
        jobDetail.focus();
      }
    };
  }
  function showPlans(data) {
    planStatus.textContent = '暂停或取消仅影响未来的唤醒。已入队的作业请单独取消。' +
      (data.proposals_enabled ? '德谬歌提出的计划需批准才会执行。' : '');
    if (data.error) planStatus.textContent = '扫描已停止，请检查服务和档案。';
    const titles = new Map();
    planList.replaceChildren();
    planHistory.replaceChildren();
    if (!data.plans.length) element(planList, 'p', '暂无计划', 'meta');
    for (const plan of data.plans) {
      const item = element(planList, 'section', null, 'trace-row');
      titles.set(plan.plan_id, plan.question);
      element(item, 'p', plan.question);
      const cadence = plan.kind === 'interval' ? '每 ' + plan.interval_seconds / 60 + ' 分钟' : kinds.get(plan.kind);
      element(item, 'p', [planStates.get(plan.status) || '未知状态', cadence, plan.scope_id,
        '剩余 ' + plan.remaining + ' 次'].join(' · '), 'meta');
      if (['active','paused','proposed'].includes(plan.status)) {
        element(item, 'p', '计划时间 ' + wakeTime(plan.due_at), 'meta');
      }
      element(item, 'p', '原因 · ' + plan.reason, 'meta');
      if (plan.filters?.project) element(item, 'p', '限定项目 · ' + plan.filters.project, 'meta');
      const row = element(item, 'div', null, 'line job-actions');
      jobLink(row, plan.parent_job_id, '查看建议依据');
      function control(action, title, confirmText) {
        const button = element(row, 'button', title);
        button.disabled = planBusy;
        button.onclick = () => {
          if (confirmText && !confirm(confirmText)) return;
          mutatePlan('control', {plan_id:plan.plan_id, action});
        };
      }
      if (plan.status === 'proposed') {
        if (data.proposals_enabled && plan.due_at > Date.now() / 1000) {
          control('approve', '批准', '批准此单次唤醒建议？执行时可能产生模型费用。');
        } else {
          element(item, 'p', '建议已过期或审批未启用。', 'meta');
        }
        control('reject', '拒绝');
      }
      if (plan.status === 'active') control('pause', '暂停');
      if (plan.status === 'paused') control('resume', '恢复', '恢复计划？若上次作业在领取前已取消，将从下个未来周期继续。其他已到期计划会尽快检查一次。');
      if (['active','paused'].includes(plan.status)) control('cancel', '取消计划', '停止后续唤醒？已入队作业仍会继续。');
      jobLink(row, plan.last_job_id);
    }
    if (!data.history.length) element(planHistory, 'p', '暂无记录', 'meta');
    for (const entry of data.history) {
      const item = element(planHistory, 'div', null, 'trace-row');
      element(item, 'p', titles.get(entry.plan_id) || entry.plan_id);
      const row = element(item, 'div', null, 'line');
      element(row, 'p', [planEvents.get(entry.action) || entry.action, jobLabels.get(entry.status),
        jobDate(entry.at ?? entry.due_at)].filter(Boolean).join(' · '), 'meta');
      jobLink(row, entry.job_id);
    }
  }

  async function loadPlans() {
    const rev = ++planRevision;
    if (!jobsEnabled() || planBusy) return;
    refreshPlans.disabled = true;
    try {
      const data = await apiGet('page/thinker_schedules');
      if (rev !== planRevision) return;
      planContent.hidden = data.enabled !== true;
      if (planContent.hidden) planStatus.textContent = '定时唤醒未启用。仍可手动提交作业。';
      else showPlans(data);
    } catch {
      if (rev !== planRevision) return;
      planContent.hidden = true;
      planStatus.textContent = '计划状态未确认，请刷新计划。';
    } finally {
      if (rev === planRevision) {
        refreshPlans.disabled = false;
        buttonState();
      }
    }
  }
  refreshPlans.onclick = loadPlans;

  async function mutatePlan(operation, body) {
    if (planBusy || !jobsEnabled() || planContent.hidden) return;
    ++planRevision;
    planBusy = refreshPlans.disabled = true;
    for (const b of planList.querySelectorAll('button')) b.disabled = true;
    buttonState();
    planNote.textContent = '正在提交…';
    try {
      await apiPost('page/thinker_schedule_' + operation, body);
      if (operation === 'create') {
        planRetry = null;
        planForm.reset();
        previewPlan();
        editor.open = false;
      }
      planNote.textContent = operation === 'create' ? '计划已创建。' : '已更新计划。';
    } catch {
      planNote.textContent = '操作未确认。请刷新后核对计划，不会自动重试。';
    } finally {
      planBusy = false;
      await loadPlans();
      load();
    }
  }
  planForm.onsubmit = event => {
    event.preventDefault();
    if (planCreate.disabled || !form.reportValidity()) return;
    const payload = questionPayload();
    if (!payload) return;
    const at = Date.parse(due.value) / 1000;
    if (!Number.isInteger(at) || at <= Date.now() / 1000 || !reason.value.trim()) {
      planNote.textContent = '请填写未来的唤醒时间和唤醒原因。';
      return;
    }
    Object.assign(payload, {
      kind:kind.value, due_at:at, reason:reason.value.trim(),
      interval_seconds:kind.value === 'interval' ? Number(minutes.value) * 60 : kind.value === 'nightly' ? 86400 : 0,
      max_runs:kind.value === 'once' ? 1 : Number(repeats.value)
    });
    if (!confirm('确认创建计划？' + wakeTime(at) + ' 起，最多检查 ' + payload.max_runs + ' 次，可能产生模型费用。')) return;
    const {request_id, ...previous} = planRetry || {};
    if (!request_id || JSON.stringify(previous) !== JSON.stringify(payload)) {
      planRetry = {...payload, request_id:crypto.randomUUID().replaceAll('-', '')};
    }
    mutatePlan('create', planRetry);
  };

  async function mutateJob(relative, payload, confirmation) {
    if (!jobsEnabled() || jobBusy) return;
    if (confirmation && !confirm(confirmation)) return;
    jobBusy = true;
    jobNote.textContent = '正在提交操作…';
    for (const n of jobDetail.querySelectorAll('button[data-mutation]')) n.disabled = true;
    try {
      await apiPost('page/thinker_job_' + relative, payload);
      jobNote.textContent = '操作已返回，请查看最新作业状态。';
    } catch {
      jobNote.textContent = '操作结果未确认，请刷新检查。不会自动重试或重复派发。';
    } finally {
      jobBusy = false;
      load();
    }
  }
  const jobTitle = job => job.job_type === 'reflect' ? ['批次反思', job.question].filter(Boolean).join(' · ') : job.question || '连接测试';
  function showJob(job) {
    jobDetail.replaceChildren();
    if (!job) {
      element(jobDetail, 'p', '选择一个作业查看详情。', 'meta');
      return;
    }
    element(jobDetail, 'h3', '作业详情');
    element(jobDetail, 'p', jobTitle(job));
    element(jobDetail, 'p', jobLabel(job) + ' · ' + (job.priority === 1 ? '人工加急' : '普通') + ' · 尝试 ' + (job.attempt_no ?? '未知'), 'meta');
    element(jobDetail, 'p', '作业编号：' + job.job_id, 'meta');
    element(jobDetail, 'p', '来源：' + (job.source === 'panel' ? '本机面板' : job.source === 'schedule' ? '唤醒计划' : job.source === 'reflection' ? '批次反思' : '未指定') + ' · 类型：' + (job.job_type === 'probe' ? '连接测试' : job.job_type === 'reflect' ? '反思' : '思考') + ' · 超时上限 ' + (Number.isFinite(job.timeout) ? job.timeout + ' 秒' : '未知'), 'meta');
    element(jobDetail, 'p', '创建 ' + jobDate(job.created_at) + ' · 开始 ' + jobDate(job.started_at) + ' · 完成 ' + jobDate(job.completed_at), 'meta');
    const archive = job.result || {};
    const elapsed = archive.elapsed_ms ?? job.elapsed_ms;
    const usage = archive.usage ?? archive.known_usage ?? job.usage;
    const cost = archive.estimated_cost_total ?? job.estimated_cost_total;
    element(jobDetail, 'p', '当前尝试：耗时 ' + (Number.isFinite(elapsed) ? (elapsed / 1000).toFixed(2) + ' 秒' : '未知') +
      ' · Token ' + (usage?.total_tokens ?? '未知') + (archive.usage_complete === false && usage ? '（部分已知）' : '') + ' · ' +
      (cost?.amount != null && cost?.currency && archive.cost_complete !== false ? '估算费用 ' + cost.amount + ' ' + cost.currency : '总费用未知'), 'meta');
    if (job.error || archive.error) element(jobDetail, 'p', job.error || archive.error, 'note');
    if (job.recovery_reason) element(jobDetail, 'p', '恢复记录：' + job.recovery_reason, 'meta');
    if (job.status === 'review' || job.status === 'interrupted') element(jobDetail, 'p', '上次执行已中断，可能有未确认的模型请求。恢复将开启新尝试，可能再次产生费用；不会自动重发。', 'note');
    const actions = element(jobDetail, 'div', null, 'line job-actions');
    const validId = typeof job.job_id === 'string' && /^[a-f0-9]{32}$/.test(job.job_id);
    function action(title, handler) {
      const b = element(actions, 'button', title);
      b.type = 'button';
      b.dataset.mutation = '1';
      b.disabled = jobBusy || !validId;
      b.onclick = handler;
    }
    if (job.status === 'queued' && job.priority !== 1) action('人工加急', () => mutateJob('expedite', {job_id:job.job_id}));
    if (['queued','running'].includes(job.status)) action('取消作业', () => mutateJob('cancel', {job_id:job.job_id}, '确认取消此作业？已发出的模型请求可能仍在结束；迟到结果不会覆盖取消状态。'));
    if (['interrupted','review'].includes(job.status) && Number.isInteger(job.attempt_no) && job.attempt_no >= 1) action('确认恢复执行', () => mutateJob('resume', {job_id:job.job_id, expected_attempt:job.attempt_no, confirmed:true}, '确认重新执行？上次请求可能已经产生费用，恢复可能再次计费。'));
    if (typeof job.run_id === 'string' && /^[a-f0-9]{32}$/.test(job.run_id)) {
      const b = element(actions, 'button', '查看关联思考档案');
      b.onclick = () => { selected = job.run_id; page = 1; load(); };
    }
    if (Array.isArray(job.attempts) && job.attempts.length > 1) {
      element(jobDetail, 'h3', '执行尝试记录');
      for (const a of job.attempts) {
        const line = element(jobDetail, 'div', null, 'line');
        element(line, 'p', '尝试 ' + (a.attempt_no ?? '未知') + ' · ' + jobLabel(a) + ' · ' + jobDate(a.started_at) + (a.recovery_reason ? ' · ' + a.recovery_reason : ''), 'meta');
        if (typeof a.run_id === 'string' && /^[a-f0-9]{32}$/.test(a.run_id)) {
          const b = element(line, 'button', '查看尝试档案');
          b.onclick = () => { selected = a.run_id; page = 1; load(); };
        }
      }
    }
  }
  async function loadJobs(rev) {
    jobsPending = false;
    if (!jobsEnabled()) return;
    try {
      const [state, listing] = await Promise.all([
        apiGet('page/thinker_job_status'), apiGet('page/thinker_jobs', {page:jobPage})
      ]);
      if (rev !== revision) return;
      const scheduler = state.scheduler || {};
      jobHealthy = state.enabled === true && scheduler.healthy === true && scheduler.running === true;
      const counts = state.counts || {};
      jobStatus.textContent = (jobHealthy ? '调度器运行中' : '调度器不可用／停止派发') +
        ' · 并发上限 ' + (state.concurrency ?? '未知') + ' · 排队上限 ' + (state.queue_limit ?? '未知') +
        (jobHealthy ? ' · 执行 ' + ((counts.running || 0) + (counts.cancelling || 0)) + ' · 排队 ' + (counts.queued || 0) : '');
      const list = Array.isArray(listing.jobs) ? listing.jobs : [];
      jobsPending = list.some(jobPending) || Number(counts.running || 0) > 0 || Number(counts.queued || 0) > 0 || Number(counts.cancelling || 0) > 0;
      if (!selectedJob) selectedJob = list[0]?.job_id || '';
      jobList.replaceChildren();
      for (const [title, matches] of [['当前运行', j => ['running','cancelling'].includes(j.status)], ['排队任务', j => j.status === 'queued'], ['历史与中断任务', j => !jobPending(j)]]) {
        const group = element(jobList, 'div', null, 'job-group');
        element(group, 'h3', title);
        const rows = list.filter(matches);
        if (!rows.length) element(group, 'p', '本页暂无记录', 'meta');
        for (const job of rows) {
          const b = element(group, 'button', null, 'entry');
          b.classList.toggle('selected', job.job_id === selectedJob);
          element(b, 'span', jobTitle(job));
          element(b, 'span', jobLabel(job) + ' · ' + (job.priority === 1 ? '加急' : '普通') + ' · ' + jobDate(job.created_at), 'meta');
          b.onclick = () => { selectedJob = job.job_id; load(); };
        }
      }
      jobPrev.disabled = jobPage <= 1;
      jobNext.disabled = !listing.has_more;
      jobPageLabel.textContent = '第 ' + jobPage + ' 页';
      const current = selectedJob ? await apiGet('page/thinker_job_detail', {job_id:selectedJob}) : null;
      if (rev !== revision) return;
      showJob(current);
    } catch {
      if (rev !== revision) return;
      jobHealthy = false;
      jobStatus.textContent = '作业状态未确认，请刷新；不会自动提交或恢复。';
      jobDetail.replaceChildren();
      jobsPending = true;
    }
  }
  jobRefresh.onclick = load;
  jobPrev.onclick = () => { if (jobPage > 1) { jobPage--; selectedJob = ''; load(); } };
  jobNext.onclick = () => { jobNext.disabled = true; jobPage++; selectedJob = ''; load(); };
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
      updateBatches();
      jobMode();
      await loadJobs(rev);
      if (rev !== revision) return;
      if (!current.busy) { activeCandidate = ''; activeStatus = ''; stoppedRun = ''; }
      buttonState();
      const list = await apiGet('page/thinker_runs', {page});
      if (rev !== revision) return;
      const active = list.runs.find(pending);
      if (active) { activeCandidate = active.run_id; activeStatus = active.status; }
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
      if (run?.run_id === (current.active_run_id || activeCandidate)) {
        activeCandidate = run.run_id;
        activeStatus = run.status;
      }
      detail(run);
      buttonState();
      if (panel.classList.contains('active') && (current.busy || pending(run) || list.runs.some(pending) || jobsPending)) {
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
      if (jobsEnabled()) { selectedJob = ticket.job_id || ticket.run_id; jobPage = 1; }
      else selected = ticket.run_id;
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
  stop.onclick = async () => {
    const id = stoppable();
    if (stop.disabled || !id || !confirm('停止当前思考？已发出的模型请求可能仍在结束，迟到的结果不会生效。')) return;
    stopping = true;
    buttonState();
    try {
      await apiPost('page/thinker_cancel', {run_id:id});
      stoppedRun = id;
      selected = id;
      page = 1;
      note.textContent = '停止请求已返回，请查看档案状态；未结束调用可能仍占用思考位。';
    } catch {
      note.textContent = '停止未确认，请刷新并检查档案状态。';
    } finally {
      stopping = false;
      buttonState();
      load();
    }
  };
  function questionPayload() {
    const selectedFilters = filters();
    if (selectedFilters === null) return null;
    const payload = {system_prompt:prompt.value, question:question.value.trim(), scope_id:scope.value};
    if (chosenScope) payload.filters = selectedFilters;
    return payload;
  }
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    sending = true;
    buttonState();
    note.textContent = '';
    try {
      const payload = questionPayload();
      if (!payload) return;
      if (jobsEnabled()) payload.priority = Number(priority.value);
      // A lost response may only reuse a request ID for an identical question and filters.
      const {request_id: previousId, ...previousPayload} = retry || {};
      if (!previousId || JSON.stringify(previousPayload) !== JSON.stringify(payload)) {
        retry = {...payload, request_id:crypto.randomUUID().replaceAll('-', '')};
      }
      const accepted = await apiPost(jobsEnabled() ? 'page/thinker_job_submit' : 'page/thinker_submit', retry);
      if (jobsEnabled()) {
        selectedJob = accepted.job_id;
        jobPage = 1;
        note.textContent = '已加入后台作业 · ' + selectedJob + '。关闭页面不会取消。';
      } else {
        selected = accepted.run_id;
        note.textContent = '已受理 · ' + selected;
      }
      retry = null;
      config.busy = pending(accepted);
      if (config.busy) { activeCandidate = accepted.run_id; activeStatus = accepted.status; }
      page = 1;
    } catch {
      note.textContent = '未确认提交结果，请先查看档案。重试相同问题将沿用请求编号。';
    } finally {
      sending = false;
      buttonState();
      load();
    }
  };
  question.oninput = buttonState;
  scope.onchange = () => { setupScope(); buttonState(); };
  bounds.oninput = bounds.onchange = buttonState;
  refresh.onclick = load;
  prev.onclick = () => { if (page <= 1) return; page--; selected = ''; load(); };
  next.onclick = () => { next.disabled = true; page++; selected = ''; load(); };
  tab.onclick = () => {
    document.querySelectorAll('.tabs .tab.active,.panel.active').forEach(node => node.classList.remove('active'));
    tab.classList.add('active');
    panel.classList.add('active');
    load();
    loadPlans();
  };
  buttonState();
});
