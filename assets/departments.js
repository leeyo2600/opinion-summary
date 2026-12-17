'use strict';
const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]').content;
let saved = {department_count: 0, summary_rows: 0}, job = null, submitting = false;
async function api(url, options = {}) {
  const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '요청을 처리하지 못했습니다.');
  return data;
}
function showError(message) { $('input-error').textContent = message; $('input-error').hidden = !message; }
function validate() {
  const useSummary = $('use-summary').checked, workbook = $('workbook').files[0], table = $('departments').files[0];
  $('workbook-row').hidden = useSummary;
  $('workbook-name').textContent = workbook ? workbook.name : '선택한 파일 없음';
  $('departments-name').textContent = table ? table.name : saved.department_count ? `저장된 부서표 사용 (${saved.department_count}개 부서)` : '처음 한 번 등록해주세요';
  $('start').disabled = submitting || !(useSummary || workbook) || !(table || saved.department_count)
    || !$('api-key').value.trim() || !$('kure-key').value.trim() || !$('consent').checked;
}
function show(view, focus = true) {
  for (const name of ['input', 'processing', 'result']) $(`${name}-view`).hidden = name !== view;
  if (focus) $(`${view}-title`).focus({preventScroll: true});
}
function renderResult() {
  const result = job.result;
  $('fatal').hidden = !job.error; $('fatal').textContent = job.error || '';
  const downloadable = Boolean(result?.download);
  $('download').hidden = $('preview').hidden = !downloadable;
  if (downloadable) $('download').href = result.download;
  const issues = result?.issues || [];
  $('result-count').hidden = !result;
  if (result) {
    $('result-count').className = `notice ${issues.length ? 'warning' : 'success'}`;
    $('result-count').textContent = `법령 ${result.total}건 중 ${result.success}건 완료${issues.length ? ' · 아래 확인사항을 확인해주세요.' : ''}`;
  }
  $('result-rows').replaceChildren(...(result?.rows || []).map((row) => {
    const tr = document.createElement('tr');
    tr.append(...row.map((value) => { const td = document.createElement('td'); td.textContent = value; return td; }));
    return tr;
  }));
  $('issues').hidden = !issues.length;
  $('issue-list').replaceChildren(...issues.map((issue) => {
    const li = document.createElement('li'), name = document.createElement('strong'), text = document.createElement('p');
    name.textContent = issue.file; text.textContent = issue.error; li.append(name, text); return li;
  }));
}
function updateJob(next) {
  const starting = job?.id !== next.id;
  job = next;
  if (job.status !== 'running') { renderResult(); show('result'); return; }
  if (starting) show('processing');
  const seconds = Math.floor(job.elapsed);
  $('elapsed').textContent = `${Math.floor(seconds / 60)}분 ${seconds % 60}초`;
  $('progress').value = job.done / Math.max(job.total, 1);
  $('progress-count').textContent = job.total ? `${job.done} / ${job.total}건 완료` : '자료 준비 중';
  $('progress-message').textContent = job.message;
  setTimeout(poll, 1000);
}
async function poll() {
  let data;
  try { data = await api(`/api/jobs/${job.id}`); $('connection-error').hidden = true; }
  catch (error) {
    $('connection-error').textContent = `진행 상태 연결을 다시 확인하고 있습니다. 실행 창을 유지해주세요. ${error.message}`;
    $('connection-error').hidden = false;
    setTimeout(poll, 2500);
    return;
  }
  updateJob(data.job);
}
async function refresh() {
  saved = await api('/api/departments/state', {headers: {'X-CSRF-Token': csrf}});
  $('api-key').value ||= saved.api_key; $('kure-key').value ||= saved.kure_key;
  if (saved.warning) { $('key-status').textContent = saved.warning; $('key-status').className = 'notice warning'; }
  $('summary-option').hidden = !saved.summary_rows;
  $('summary-label').textContent = `방금 만든 요약 결과 사용 (${saved.summary_rows}건)`;
  $('use-summary').checked = Boolean(saved.summary_rows);
  validate();
}
for (const button of document.querySelectorAll('.secret-toggle')) button.addEventListener('click', () => {
  const input = $(button.getAttribute('aria-controls')), visible = input.type === 'password';
  input.type = visible ? 'text' : 'password';
  button.textContent = visible ? '숨기기' : '보기';
  button.setAttribute('aria-label', button.getAttribute('aria-label').replace(/(보기|숨기기)$/, button.textContent));
});
$('department-form').addEventListener('input', () => { showError(''); validate(); });
$('department-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if ($('start').disabled) return;
  const data = new FormData();
  if ($('use-summary').checked) data.append('use_summary', 'true'); else data.append('workbook', $('workbook').files[0]);
  if ($('departments').files[0]) data.append('departments', $('departments').files[0]);
  data.append('api_key', $('api-key').value.trim()); data.append('kure_key', $('kure-key').value.trim()); data.append('consent', 'true');
  submitting = true; validate(); showError('');
  try {
    const response = await api('/api/departments/jobs', {method: 'POST', headers: {'X-CSRF-Token': csrf}, body: data});
    $('consent').checked = false; $('workbook').value = $('departments').value = '';
    updateJob(response.job);
  } catch (error) { showError(error.message); }
  finally { submitting = false; validate(); }
});
$('restart').addEventListener('click', () => { show('input'); refresh().catch((error) => showError(error.message)); });
refresh().then(() => {
  // 요약 화면에서 '이 결과로 찾기'로 온 경우에는 지난 결과 대신 입력 화면을 보여준다.
  const fresh = new URLSearchParams(location.search).has('new');
  if (saved.job && (saved.job.status === 'running' || !fresh)) updateJob(saved.job);
}).catch((error) => showError(error.message));
