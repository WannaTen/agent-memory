// This module is loaded only when /api/status advertises digest_queue.
// The classic script in index.html owns navigation, i18n, API calls and state.
const sheet = document.createElement('link');
sheet.rel = 'stylesheet';
sheet.href = '/workflow.css';
document.head.append(sheet);

const labels = {
  'missing':'漏返', 'partial':'部分返回', 'resume':'继续', 'retry':'重试',
  'Setup & processing': '引导与处理范围',
  'Who should organize long-term memory?': '用哪个工具和模型整理长期记忆？',
  'Choose a provider': '请选择接入方式', 'Choose a Code Agent': '请选择 Code Agent',
  'Memory Code Agent': '长期记忆整理工具', 'Digest Code Agent': '会话摘要工具',
  'Custom command': '自定义命令', 'Agent default': '留空使用工具默认模型',
  'Memory model': '长期记忆模型', 'Digest model': '会话摘要模型',
  'Use the same agent and model for summaries': '会话摘要共用同一工具和模型',
  'Code Agent (CLI)': 'Code Agent（命令行）',
  'Connection': '接入方式', 'Model ID': '模型名称', 'Command': '模型命令',
  'Keep a local index only': '暂不配置，仅建本地索引',
  'Save model choice': '保存模型选择', 'Test saved models': '测试已保存模型',
  'Try a temporary demo': '试用临时示例', 'Connect sources': '接入来源',
  'What should the Hub process?': '哪些内容交给模型处理？',
  'Message range': '消息范围', 'New messages only': '仅首次扫描后的新消息',
  'Recent messages': '最近一段时间的消息', 'All history': '全部历史',
  'Legacy session window': '沿用旧版会话窗口', 'Days': '天数',
  'Projects (optional)': '限定项目（可选）', 'All projects': '全部项目',
  'Digest calls per run': '每轮摘要调用上限', 'Scan locally': '扫描已启用来源',
  'Preview scope': '预览范围', 'Apply scope': '确认处理范围',
  'Only enabled sources are indexed locally. Separate project names with commas. This setting also applies to future scans.':
    '仅在本地索引已开启的来源。项目名用英文逗号分隔，留空表示全部。选择也适用于后续扫描。',
  'Preview reads the local index without calling a model. The limit includes retries. Use 0 for unlimited calls.':
    '预览只读取本地索引，不调用模型。摘要上限包含重试，0 表示不限次数。',
  'Pause after batch': '本批完成后暂停', 'Resume': '继续处理', 'Retry failed only': '只重试失败项',
  'Signals only (experimental)': '仅含长期线索的会话（试用）',
  'Processing policy': '处理方式', 'Automatic': '自动判断', 'Index only': '仅索引',
  'Summary only': '仅摘要', 'Consider for memory': '允许提炼记忆',
  'Apply to this session': '应用到此会话', 'Digest model ID (optional)': '摘要模型名称（可选，留空则共用）',
  'Set the endpoint and key on the server. Both models use the same endpoint.':
    '在服务端设置地址和密钥，两个模型共用同一接口。',
  'Choose the history range on Overview': '到概览选择历史范围',
};
Object.assign(translations, labels);
translations['Re-digest recent sessions'] = '重新摘要所选范围';
english['Re-digest recent sessions'] = 'Re-digest selected scope';
translations.REDIGEST_CONFIRM = '删除当前处理范围内的旧摘要并重置进度？已有记忆和证据保留。下次更新将消耗模型额度。';
english.REDIGEST_CONFIRM = 'Remove old digests and reset progress in the selected scope? Memories and evidence stay. The next update uses model credits.';
translations.Digested = '处理状态';
english.Digested = 'Processing';
const text = (key, tag='span') => `<${tag} data-i18n="${esc(key)}">${esc(t(key))}</${tag}>`;
const choice = (id, key) => `<option value="${id}" data-i18n="${esc(key)}">${esc(t(key))}</option>`;
const policyChoices = choice('auto','Automatic') + choice('index','Index only') + choice('digest','Summary only');
const button = (id, key, primary=false) => `<button type="button" class="btn${primary?' primary':''}" id="${id}" data-i18n="${esc(key)}">${esc(t(key))}</button>`;
const field = (id, key, input) => `<div class="field"><label for="${id}" data-i18n="${esc(key)}">${esc(t(key))}</label>${input}</div>`;
const select = (id, options) => `<select id="${id}">${options}</select>`;
const input = (id, attrs='') => `<input id="${id}" ${attrs}>`;

$('#startGuide').insertAdjacentHTML('beforebegin', `
<section class="section stack" id="digestQueue" hidden>
  <div class="queue-title">
    <h2><span id="queueLabel"></span><small id="queueRatio"></small></h2>
    <div class="actions">${button('pauseQueue','Pause after batch')}${button('resumeQueue','Resume',true)}${button('retryQueue','Retry failed only')}</div>
  </div>
  <div class="queue-track" role="progressbar" aria-label="Digest" aria-valuemin="0" aria-valuemax="100"></div>
  <div class="queue-stats"></div>
  <div class="sub" id="queueMessage" role="status"></div>
  <details id="queueErrors"><summary></summary><section></section></details>
</section>
<details class="setup section" id="setup">
  <summary>${text('Setup & processing')}<span class="sub" id="setupSummary"></span></summary>
  <div class="form" id="modelSetup">
    <div class="question"><span class="label-step">01</span>${text('Who should organize long-term memory?')}</div>
    <div class="hint" id="agentDiscovery"></div>
    <div class="setup-grid">
      ${field('setupProvider','Connection',select('setupProvider',choice('','Choose a provider') + choice('cli','Code Agent (CLI)') + choice('api','OpenAI-compatible API') + choice('index','Keep a local index only')))}
      ${field('memoryRunner','Memory Code Agent',select('memoryRunner',''))}
      ${field('setupMemory','Memory model',input('setupMemory','autocomplete="off"'))}
    </div>
    <label class="check"><input type="checkbox" id="sameModel" checked>${text('Use the same agent and model for summaries')}</label>
    <div class="setup-grid" id="digestChoice">
      ${field('digestRunner','Digest Code Agent',select('digestRunner',''))}
      ${field('setupDigest','Digest model',input('setupDigest','autocomplete="off"'))}
    </div>
    <div class="hint" id="modelInfo"></div>
    <div class="actions">${button('saveModels','Save model choice',true)}${button('testModels','Test saved models')}${button('testDemo','Try a temporary demo')}</div>
    <div id="trialResult" class="results" role="status"></div>
  </div>
  <div class="form" id="rangeSetup">
    <div class="question"><span class="label-step">02</span>${text('What should the Hub process?')}</div>
    <div class="hint">${text('Only enabled sources are indexed locally. Separate project names with commas. This setting also applies to future scans.')}</div>
    <div class="actions">${button('connectSources','Connect sources')}${button('scanLocal','Scan locally')}<span class="sub" id="loadedCount"></span></div>
    <div class="setup-grid">
      ${field('historyMode','Message range',select('historyMode',choice('new','New messages only')+choice('recent','Recent messages')+choice('all','All history')+choice('index','Index only')+choice('legacy','Legacy session window')))}
      ${field('historyProjects','Projects (optional)',input('historyProjects','list="knownProjects" data-i18n-placeholder="All projects"')+'<datalist id="knownProjects"></datalist>')}
      ${field('maxCalls','Digest calls per run',input('maxCalls','type="number" min="0" step="1" required'))}
      ${field('historyDays','Days',input('historyDays','type="number" min="0" step="1" required'))}
    </div>
    <div class="hint" id="scopeHint"></div>
    <div class="actions">${button('previewRange','Preview scope')}${button('applyRange','Apply scope',true)}</div>
    <div id="rangeResult" class="results" role="status"></div>
    <div class="hint">${text('Preview reads the local index without calling a model. The limit includes retries. Use 0 for unlimited calls.')}</div>
  </div>
</details>`);
$('#apiModel').insertAdjacentHTML('afterend', field('digestModel','Digest model ID (optional)', input('digestModel','name="digest_api_model"')));
$('#apiModel .hint').dataset.i18n = 'Set the endpoint and key on the server. Both models use the same endpoint.';
$('#sourceForm [name="kind"]').closest('.field').insertAdjacentHTML('afterend', field('sourceProcess','Processing policy', '<select id="sourceProcess" name="processing">'+policyChoices+choice('signals','Signals only (experimental)')+'</select>'));
$('#sourceProcess').insertAdjacentHTML('afterend','<span class="hint" id="signalHint" hidden></span>');
$('#sourceProcess').onchange = () => {
  $('#signalHint').hidden = $('#sourceProcess').value !== 'signals';
  $('#signalHint').textContent = tr('Only matches selected Chinese or English phrases about preferences, constraints or findings. This can miss important work. Override in Sessions.',
    '仅按中英文纠正、偏好、约束和排障发现等关键词筛选。可能漏记，可在会话页手动放行。');
};
$('#sessionDetail .sectionhead').insertAdjacentHTML('afterend', `<div class="actions" id="sessionPolicy"><span class="sub"></span>
  <select class="search" aria-label="Processing policy">${policyChoices}${choice('learn','Consider for memory')}</select>
  ${button('applySession','Apply to this session')}</div>`);
$('#sources .lede').insertAdjacentHTML('afterend', `<div class="stack">${button('goRange','Choose the history range on Overview')}</div>`);
$('#settingsForm [name="summarize_since_days"]').closest('.field').hidden = true;
$('#settingsForm [name="summarize_since_days"]').disabled = true;
MAP_FIELDS.push('parent','relation');
applyLanguage();

let initialized = false, dirtyModel = false, dirtyRange = false, previewKey = null;
function sharedModel() {
  return $('#sameModel').checked;
}
const runners = {codex:'Codex', claude:'Claude Code', droid:'Droid'};
const stages = ['memory','digest'];
const modelInput = stage => stage === 'memory' ? $('#setupMemory') : $('#setupDigest');
const runnerInput = stage => $('#' + stage + 'Runner');
function modelFields() {
  const provider = $('#setupProvider').value;
  const cli = provider === 'cli', active = cli || provider === 'api';
  const info = state.status.model_setup;
  const available = info?.available_agents || [];
  const detected = available.map(id => runners[id]).filter(Boolean).join(', ');
  $('#agentDiscovery').textContent = !info ? tr('Legacy Hub. Use the full CLI command.', '旧版 Hub，请填写完整 CLI 命令。')
    : detected ? tr('Hub CLI detection: ', 'Hub 端检测到的命令：') + detected +
        tr('. Sign-in has not been verified. Your client can use a different agent.',
           '。仅检查命令是否存在，未验证登录。接入记忆的客户端可以与整理工具不同。')
      : tr('No preset CLI detected on the Hub. Install one in the Hub environment or use an API, a trusted command or local indexing.',
           'Hub 端未检测到内置工具。可在 Hub 运行环境安装，也可选择模型 API、自定义命令或仅建本地索引。');
  for (const stage of stages) {
    const select = runnerInput(stage), input = modelInput(stage);
    const custom = cli && select.value === 'custom';
    select.closest('.field').hidden = !cli || !info;
    input.closest('.field').hidden = !active;
    const key = custom ? 'Command' : stage === 'memory' ? 'Memory model' : 'Digest model';
    input.previousElementSibling.dataset.i18n = key;
    input.previousElementSibling.textContent = t(key);
    input.placeholder = custom ? 'command' : cli ? t('Agent default') : 'model-id';
    input.disabled = cli && !select.value;
  }
  $('#sameModel').closest('.check').hidden = !active;
  $('#digestChoice').hidden = !active || sharedModel();
  $('#testModels').hidden = $('#testDemo').hidden = !active;
  $('#saveModels').disabled = !provider;
  const description = !provider ? tr('Choose a CLI, an API or local indexing.', '选择 Code Agent、模型 API 或仅建本地索引。')
    : provider === 'index' ? tr('No automatic model calls. Existing model settings are retained.', '不自动调用模型，保留已有模型设置。')
    : cli ? tr('Leave the model ID blank to use the CLI default. Only enter trusted commands.', '使用内置工具时可留空模型名以沿用默认模型。自定义命令只填写可信程序。')
    : state.status.api_base_set ? tr('Both models use the same endpoint.', '摘要和长期记忆模型共用已配置的接口。')
    : tr('Set AMH_API_BASE and optional AMH_API_KEY on the server first.', '请先在服务端设置 AMH_API_BASE 和可选的 AMH_API_KEY。');
  $('#modelInfo').textContent = description + (!active ? '' : tr(' Tests may cost credits. The demo uses two fictional conversations.', ' 测试可能产生费用。演示使用两段虚构会话。'));
}
function fillModel(provider, c) {
  const cli = provider === 'cli', info = state.status.model_setup;
  const main = cli ? c.memory_agent_command : c.api_model;
  const digest = cli ? c.digest_agent_command : c.digest_api_model;
  $('#sameModel').checked = !digest || digest === main;
  for (const stage of stages) {
    const select = runnerInput(stage);
    const saved = stage === 'digest' && digest ? 'digest' : 'memory';
    const selected = info?.[saved] || {agent:'custom'};
    const options = [choice('', 'Choose a Code Agent')];
    for (const [id, label] of Object.entries(runners)) {
      if (info?.available_agents.includes(id)) options.push(choice(id, label));
      else if (selected.agent === id) options.push(choice(id, label + tr(' (not detected)', '（未检测到）')));
    }
    select.innerHTML = options.join('') + choice('custom', 'Custom command');
    select.value = selected.agent;
    const raw = saved === 'memory' ? main : digest;
    modelInput(stage).value = cli && selected.agent !== 'custom' ? selected.model || '' : raw || '';
  }
}
for (const stage of stages) {
  runnerInput(stage).onchange = () => {
    // A command must never become a model argument when switching tools.
    modelInput(stage).value = '';
    modelFields();
  };
}
function rangeFields() {
  const mode = $('#historyMode').value;
  $('#historyDays').closest('.field').hidden = !['legacy','recent'].includes(mode);
  $('#historyDays').min = mode === 'recent' ? '1' : '0';
  $('#scopeHint').textContent = ({
    new: tr('The first scan establishes a boundary for each source. Earlier messages stay local, even if an old session continues.', '每个来源首次扫描时建立分界。即使旧会话接着聊，之前的消息也不会送去摘要。'),
    recent: tr('Filter by message time. Undated history from the first scan stays local.', '按每条消息的时间筛选。首次扫描中缺少日期的旧消息留在本机。'),
    all: tr('Includes undated history. A large backlog may require many model calls.', '包括没有时间戳的历史。大量积压可能产生较高的模型费用。'),
    index: tr('No automatic summaries or memory updates.', '只在本地建索引，不自动生成摘要或更新记忆。'),
    legacy: tr('Original behavior. Updated sessions may include old messages. 0 days includes all history.', '沿用原有窗口。最近更新的会话可能包含更早的消息。0 天表示全部历史。'),
  })[mode];
}
function clearPreview() {
  previewKey = null;
  $('#rangeResult').textContent = '';
  $('#applyRange').disabled = true;
}
$('#modelSetup').oninput = () => { dirtyModel = true; $('#trialResult').textContent = ''; };
$('#setupProvider').onchange = e => { fillModel(e.target.value, state.status.config); modelFields(); };
$('#sameModel').onchange = () => {
  if (!sharedModel() && !runnerInput('digest').value) runnerInput('digest').value = runnerInput('memory').value;
  modelFields();
};
$('#rangeSetup').oninput = () => { dirtyRange = true; clearPreview(); rangeFields(); };
$('#connectSources').onclick = () => go('sources');
$('#goRange').onclick = () => { go('overview'); $('#setup').open = true; $('#rangeSetup').scrollIntoView({block:'center'}); };
$('#scanLocal').onclick = async () => { clearPreview(); await $('#refresh').onclick(); };
function checkSettings() {
  if (state.settingsDirty) throw new Error(tr('Save or discard Settings edits first', '请先保存设置页的改动，或刷新放弃改动'));
}
$('#saveModels').onclick = async () => {
  checkSettings();
  const provider = $('#setupProvider').value;
  const cli = provider === 'cli';
  function selection(stage) {
    const value = modelInput(stage).value.trim();
    if (!cli) return {model:value};
    const agent = runnerInput(stage).value;
    return agent === 'custom' ? {agent, command:value} : {agent, model:value};
  }
  if (!provider) return;
  if (provider !== 'index' && state.status.config.auto_memory && dirtyModel &&
      !confirm(tr('Automatic updates are on. Future runs will use the selected models. Save?',
                  '自动更新已开启，后续更新将使用本次选择的模型。确认保存？'))) return;
  const body = {provider};
  if (provider !== 'index') {
    body.memory = selection('memory');
    if (!sharedModel()) body.digest = selection('digest');
  }
  if (state.status.model_setup) {
    await api('/api/model/setup', body);
  } else {
    // A previous server may be reading the new frontend from a shared checkout.
    const main = $('#setupMemory').value.trim(), digest = $('#setupDigest').value.trim();
    const patch = {model_provider:provider};
    if (provider !== 'index' && (!main || (!sharedModel() && !digest))) return toast(tr('Enter a model or command', '请填写模型或命令'));
    if (cli) Object.assign(patch, {memory_agent_command:main, digest_agent_command:sharedModel() ? '' : digest});
    if (provider === 'api') Object.assign(patch, {api_model:main, digest_api_model:sharedModel() ? '' : digest});
    if (state.status.config.history_mode === 'index') patch.history_mode = 'new';
    await api('/api/config', provider === 'index' ? {history_mode:'index',auto_memory:false} : patch);
  }
  dirtyModel = false;
  if (provider === 'index' || state.status.config.history_mode === 'index') { dirtyRange = false; clearPreview(); }
  await load();
  toast(t('Saved'));
};
async function testModel(button, demo) {
  checkSettings();
  if (dirtyModel) return toast(tr('Save model choices first', '请先保存模型选择'));
  const output = $('#trialResult');
  button.disabled = true;
  output.textContent = tr('Waiting for the model…', '等待模型响应…');
  try {
    const result = await api(demo ? '/api/demo' : '/api/model/test', {});
    output.textContent = !demo ? tr('The saved models returned valid JSON.', '已保存的模型均返回有效 JSON。')
      : tr(`${result.events} messages · ${result.digests} digests`, `${result.events} 条消息 · ${result.digests} 条摘要`) +
        '\n' + (result.query ? result.query+'\n'+result.text : tr('No long-term memory retained.', '模型没有保留长期记忆。'));
  } catch (err) { output.textContent = err.message; } finally { button.disabled = false; }
}
$('#testModels').onclick = e => testModel(e.currentTarget, false);
$('#testDemo').onclick = e => testModel(e.currentTarget, true);

const decisions = {
  skipped:['Skipped','已跳过'],
  routine:['No signal','无长期线索'], ready:['Ready','待摘要'], waiting:['Idle wait','等空闲'], short:['Too short','消息较少'],
  failed:['Failed','失败'], done:['Processed','已处理'], history:['Out of range','范围外'],
  disabled:['Off','来源关闭'], project:['Other project','项目未选'], index:['Index only','仅索引'],
  source:['Source rule','来源规则'], override:['Index only','仅索引'], baseline:['First scan','待首次扫描'],
  delegated:['Subtask','子任务'], relay:['Relay','转交消息'], automation:['Automated','自动任务'],
};
const decision = key => decisions[key] ? tr(...decisions[key]) : key;
export const decisionLabel = s => decision(s.decision);
const rangeKey = () => {
  const mode = $('#historyMode').value;
  if (!$('#maxCalls').reportValidity()) return null;
  if (['legacy', 'recent'].includes(mode) && !$('#historyDays').reportValidity()) return null;
  return {history_mode:mode, history_projects:$('#historyProjects').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean),
    summarize_since_days:+$('#historyDays').value, pipeline:{digest_run_batches:+$('#maxCalls').value}};
};
$('#previewRange').onclick = async () => {
  const patch = rangeKey();
  if (!patch) return;
  clearPreview();
  const result = await api('/api/history/preview', patch);
  if (JSON.stringify(rangeKey()) !== JSON.stringify(patch)) return;
  $('#knownProjects').replaceChildren(...Object.keys(result.projects).filter(Boolean).map(p=>new Option(p,p)));
  const detail = Object.entries(result.counts).map(([k,n])=>`${decision(k)} ${num(n)}`).join('  ·  ');
  $('#rangeResult').textContent = [
    tr(`${num(result.total)} sessions · ${num(result.counts.ready)} ready · ~${num(result.chars)} message characters`,
       `${num(result.total)} 个会话 · ${num(result.counts.ready)} 个待摘要 · 约 ${num(result.chars)} 个消息字符`),
    detail,
    tr('Estimated digest calls', '预计摘要调用') + ' ≈ ' + num(result.estimated_digest_calls),
    tr(`${result.unknown_dates} sessions have undated messages. Excludes prompts, retries and memory updates.`, `${result.unknown_dates} 个会话有无日期消息。估算未计提示词、重试和后续记忆整理。`)
  ].join('\n');
  previewKey = JSON.stringify(patch);
  $('#applyRange').disabled = false;
};
$('#applyRange').onclick = async () => {
  checkSettings();
  const patch = rangeKey();
  if (!patch || !previewKey || JSON.stringify(patch) !== previewKey) return clearPreview();
  if (state.status.config.auto_memory && patch.history_mode !== 'index' &&
      !confirm(tr('Automatic updates are on. Selected messages may be sent to the model. Continue?', '已开启自动更新，所选内容可能在下一轮发给模型。确定应用？'))) return;
  await api('/api/config', patch);
  dirtyRange = false;
  clearPreview();
  await load();
  toast(tr('Scope saved. Use Update memory to start a manual run.', '已保存范围。可点「更新记忆」手动开始。'));
};

export function editSource(spec) {
  $('#sourceProcess').value = spec.processing || 'auto';
  $('#sourceProcess').onchange();
}
export function sessionOptions(s) {
  const box = $('#sessionPolicy');
  box.hidden = !s;
  if (!s) return;
  const action = {index:'Index only', digest:'Summary only', learn:'Consider for memory'};
  const description = [decisionLabel(s), t(action[s.processing]), s.relation && decision(s.relation),
    s.parent_ref && tr('Parent ', '父会话 ') + s.parent_ref, s.digest_error].filter(Boolean);
  $('#sessionPolicy .sub').textContent = [...new Set(description)].join(' · ');
  $('#sessionPolicy select').value = s.override || 'auto';
}
$('#applySession').onclick = async () => {
  const id = state.openSession, action = $('#sessionPolicy select').value;
  if (action === 'learn' && !confirm(tr('Eligible messages and saved summaries from this session can be sent for memory extraction. Continue?',
        '此会话符合范围的消息和已保存的摘要将允许交给模型提炼长期记忆。确认放行？'))) return;
  await api('/api/session/action', {id,action});
  clearPreview();
  await load();
  if (state.openSession === id) await openSession(id);
  toast(tr('Policy saved. History and project limits still apply.', '已保存会话策略，仍遵守历史和项目范围。'));
};

export async function run(mode) {
  if (dirtyRange || dirtyModel || state.settingsDirty) return toast(tr('Save pending changes before running.', '请先保存尚未生效的设置。'));
  const r = await api('/api/memory/run', {mode});
  if (!r.started) {
    const reasons = {model:['Choose a model first','请先选择模型'], paused:['Resume the paused queue','请使用「继续处理」'],
      index:['Index only is selected','当前为仅索引模式'], unchanged:['No eligible input','没有符合条件的输入']};
    toast(tr(...(reasons[r.reason] || ['Already running','任务正在运行'])));
  } else toast(tr('Started in the background','已在后台启动'));
  await load();
}
$('#pauseQueue').onclick = async () => { await api('/api/memory/pause', {}); await load(); };
$('#resumeQueue').onclick = () => run('resume');
$('#retryQueue').onclick = () => run('retry');

function renderQueue(q,job) {
  const states = {idle:['Digest queue','摘要队列'],running:['Summarizing','正在摘要'],pausing:['Pausing after this batch','本批完成后暂停'],
    paused:['Digest paused','摘要已暂停'],complete:['Digest complete','摘要已完成'],partial:['Digest finished with failures','部分摘要失败']};
  const reasons = {user:['Paused by user','已按要求暂停'],budget:['Call limit reached. Resume for another allowance.', '本轮调用次数已用完。继续处理会开启下一轮额度。'],
    interrupted:['Interrupted. Resume from the last commit.','运行中断，可从已保存的位置继续。'],
    auth:['Check provider authentication','请检查模型认证'],quota:['Provider quota exhausted','模型额度已耗尽'],
    provider:['Provider unavailable','模型服务暂时不可用'],rate_limit:['Provider rate limit','触发模型限流'],
    configuration:['Check the model settings','请检查模型配置']};
  $('#digestQueue').hidden = !q.total && !q.failed_total && q.state === 'idle';
  $('#queueLabel').textContent = tr(...states[q.state]);
  const handled = q.done + q.skipped + q.failed;
  $('#queueRatio').textContent = tr(`${handled} / ${q.total} processed`,`已处理 ${handled} / ${q.total}`);
  const stats = {done:['Done','完成'],skipped:['Skipped','跳过'],running:['Running','处理中'],failed:['Failed','失败'],pending:['Pending','等待中']};
  const percent = n => q.total ? n * 100 / q.total : 0;
  $('.queue-track').setAttribute('aria-valuenow', Math.floor(percent(handled)));
  $('.queue-track').innerHTML = ['done','skipped','failed','running'].map(k=>`<i class="${k}" style="width:${percent(q[k])}%"></i>`).join('');
  $('.queue-stats').innerHTML = Object.entries(stats).map(([k,label])=>`<span class="${k==='failed' && q.failed ? 'negative':''}">${tr(...label)}<strong>${num(q[k])}</strong></span>`).join('');
  const message = [tr(`${q.calls} digest calls · ${q.digests} digests · ${q.chunks} processed chunks`,
                     `${q.calls} 次摘要调用 · ${q.digests} 份摘要 · ${q.chunks} 个已处理片段`)];
  if (q.active.length) {
    const a = q.active[0];
    message.push(tr(`${a.title} · part ${a.chunks+1} · through #${a.current_end}`,
      `${a.title} · 第 ${a.chunks+1} 段 · 处理到记录 #${a.current_end}`) + (q.active.length>1 ? tr(` and ${q.active.length-1} more`,` 等 ${q.active.length} 个会话`):''));
  }
  if (reasons[q.reason]) message.push(tr(...reasons[q.reason]));
  if (q.resume_after) message.push(tr('Auto mode can resume on a scan after ','自动模式可在下次扫描时恢复，最早 ')+new Date(q.resume_after).toLocaleString());
  if (q.retry && q.state === 'complete') message.push(tr('Retry finished. Run Update memory to merge eligible digests.', '重试已完成。点「更新记忆」整理符合条件的摘要。'));
  $('#queueMessage').textContent = message.join('\n');
  $('#pauseQueue').hidden = q.state !== 'running';
  $('#resumeQueue').hidden = q.state !== 'paused' || job.running;
  $('#retryQueue').hidden = !q.failed_total || job.running || q.state === 'paused';
  $('#queueErrors').hidden = !q.failed_total;
  $('#queueErrors summary').textContent = tr(`${q.failed_total} unresolved failures · latest 30`,`${q.failed_total} 个未解决的失败项 · 最多显示最近 30 个`);
  $('#queueErrors section').replaceChildren(...q.errors.map(f => {
    const el = document.createElement('div');
    el.textContent = `${f.project || '—'} · ${f.title || f.session_id} · #${f.from_seq}–${f.to_seq} · ${f.error}`;
    return el;
  }));
}
export function render() {
  const {config:c,counts,digest_queue:q,job} = state.status;
  $('#startGuide').hidden = true;
  $('#digestModel').closest('.field').hidden = $('#settingsForm').elements.model_provider.value !== 'api';
  if (!initialized) {
    $('#setup').open = !counts.memories.active && (!counts.sessions || state.status.model_setup?.status === 'unconfigured');
    initialized = true;
    clearPreview();
  }
  if (!dirtyModel) {
    const provider = c.history_mode === 'index' ? 'index' :
      state.status.model_setup?.status === 'unconfigured' && !c.digest_agent_command && !c.digest_api_model ? '' : c.model_provider;
    $('#setupProvider').value = provider;
    fillModel(provider, c);
  }
  modelFields();
  if (!dirtyRange) {
    $('#historyMode').value = c.history_mode;
    $('#historyMode option[value=legacy]').hidden = c.history_mode !== 'legacy';
    $('#historyDays').value = c.summarize_since_days;
    $('#maxCalls').value = c.pipeline.digest_run_batches;
    $('#historyProjects').value = c.history_projects.join(', ');
  }
  rangeFields();
  $('#loadedCount').textContent = tr(`${num(counts.sessions)} indexed sessions`, `本地已索引 ${num(counts.sessions)} 个会话`);
  const model = c.model_provider === 'api' ? c.api_model :
    c.memory_agent_command ? runners[state.status.model_setup?.memory_agent] || 'CLI' : '';
  $('#setupSummary').textContent = [c.history_mode === 'index' ? '' : model || t('agent not configured'),
    $('#historyMode option[value="'+c.history_mode+'"]').textContent].filter(Boolean).join(' · ');
  if (q.state === 'paused') $('#runMemory').disabled = true;
  if (job.result?.paused) $('#jobError').textContent = tr('Paused','已暂停');
  renderQueue(q,job);
}

// A small status endpoint catches auto-started runs even if the page was idle.
// Keep the last queue visible after reload without fetching full session bodies every tick.
let polling = false, lastPoll = 0;
export async function poll() {
  if (polling || document.hidden || !state.status) return;
  if (!state.status.job.running && Date.now() - lastPoll < 8000) return;
  lastPoll = Date.now();
  polling = true;
  try {
    const {job,digest_queue:q} = await api('/api/memory/progress');
    const old = state.status.job;
    if (old.running !== job.running || old.finished_at !== job.finished_at) {
      await load();
    } else if (job.running || state.status.digest_queue.updated_at !== q.updated_at) {
      state.status.job = job;
      state.status.digest_queue = q;
      renderProgress();
      renderQueue(q,job);
      $('#jobState').textContent = job.running ? tr('Updating memory · ', '正在更新记忆 · ') + stageName(job.step) : t('Watching');
    }
  } catch (err) {
    if (state.status?.job.running) $('#progressWaiting').textContent = err.message;
  } finally { polling = false; }
}
