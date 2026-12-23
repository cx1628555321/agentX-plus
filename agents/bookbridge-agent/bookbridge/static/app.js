'use strict';

const $ = id => document.getElementById(id);
const labels = {
  queued: '等待翻译', running: '正在翻译', paused: '已暂停', failed: '翻译中断',
  cancelled: '已停止', completed: '翻译完成', completed_with_warnings: '待校对',
};
const styles = {
  faithful: '贴近原意，表达自然，适合大多数书稿。',
  literary: '注重文字的节奏与意境，适合小说与散文。',
  plain: '表达简洁、清楚，适合知识类与实用类读物。',
};
let inputMode = 'paste', activeId = null, currentJob = null, chunkIndex = 0;
let editing = false, busy = false, disconnected = false, selectedFile = null;
let generation = 0, chunkSignature = '', navSignature = '', historySignature = '';
let viewArchived = false, reviewKey = '';
const pageSize = 80;

function notice(message = '') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

async function api(path, options = {}) {
  const response = await fetch(path, { cache: 'no-store', ...options });
  if (!response.ok) {
    const error = new Error(response.status === 413 ? '书稿超过大小限制，请选择较小的文件。'
      : response.status === 422 ? '请检查书稿内容和术语填写后再试。'
      : response.status === 409 ? '译稿状态已更新，请稍后重试。'
      : '暂时无法完成操作，请稍后重试。');
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

const jsonOptions = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

function glossary() {
  const entries = Object.create(null);
  for (const line of $('glossary').value.split('\n').filter(value => value.trim())) {
    const separator = line.indexOf('=');
    if (separator < 1 || !line.slice(separator + 1).trim()) throw new Error('请按“原文 = 译文”的格式填写，每行一条。');
    const key = line.slice(0, separator).trim();
    if (Object.hasOwn(entries, key)) throw new Error(`“${key}”填写了多次，请保留一种译法。`);
    const value = line.slice(separator + 1).trim();
    if (key.length > 80 || value.length > 120) throw new Error('术语过长，请使用简短的词语和对应译法。');
    entries[key] = value;
  }
  if (Object.keys(entries).length > 100) throw new Error('一次最多约定 100 条术语。');
  return entries;
}

function payload() {
  const title = $('title').value.trim() || $('source').value.trim().split('\n')[0].slice(0, 40) || '未命名译稿';
  return { title, text: $('source').value, target: $('target').value, style: $('style').value, chunk_chars: 500, glossary: glossary() };
}

function setMode(mode) {
  inputMode = mode;
  for (const name of ['paste', 'upload']) {
    $(`${name}-panel`).hidden = name !== mode;
    $(`${name}-tab`).classList.toggle('active', name === mode);
    $(`${name}-tab`).setAttribute('aria-pressed', String(name === mode));
  }
}
$('paste-tab').onclick = () => setMode('paste');
$('upload-tab').onclick = () => setMode('upload');
$('source').oninput = () => { $('char-count').textContent = `${Array.from($('source').value).length.toLocaleString()} 字`; };
$('style').onchange = () => { $('style-hint').textContent = styles[$('style').value]; };

function chooseFile(file) {
  selectedFile = file || null;
  $('file-label').textContent = file ? file.name : '拖入书稿，或点击选择';
  if (file && !$('title').value.trim()) $('title').value = file.name.replace(/\.(txt|text)$/i, '').slice(0, 120);
}
$('file').onchange = () => chooseFile($('file').files[0]);
for (const type of ['dragenter', 'dragover']) $('drop-zone').addEventListener(type, event => {
  event.preventDefault(); $('drop-zone').classList.add('drag');
});
for (const type of ['dragleave', 'drop']) $('drop-zone').addEventListener(type, event => {
  event.preventDefault(); $('drop-zone').classList.remove('drag');
});
$('drop-zone').addEventListener('drop', event => chooseFile(event.dataTransfer.files[0]));

$('create-form').onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  busy = true;
  $('start-button').disabled = true;
  $('start-button').textContent = '正在提交…';
  try {
    notice();
    let job;
    if (inputMode === 'upload') {
      if (!selectedFile) throw new Error('请先选择一份 TXT 书稿。');
      if (!/\.(txt|text)$/i.test(selectedFile.name)) throw new Error('请选择 TXT 格式的书稿。');
      if (selectedFile.size > 8 * 1024 * 1024) throw new Error('文件过大，请选择不超过 8 MB 的书稿。');
      const values = payload(), data = new FormData();
      data.set('file', selectedFile);
      for (const key of ['title', 'target', 'style', 'chunk_chars']) data.set(key, values[key]);
      data.set('glossary', JSON.stringify(values.glossary));
      job = await api('/api/uploads', { method: 'POST', body: data });
    } else {
      const values = payload();
      if (!values.text.trim()) throw new Error('请先粘贴需要翻译的中文书稿。');
      job = await api('/api/jobs', jsonOptions('POST', values));
    }
    viewArchived = false;
    await openJob(job.id);
  } catch (error) { notice(error.message); }
  finally { busy = false; $('start-button').disabled = false; $('start-button').textContent = '开始翻译'; }
};

function mayLeaveEditor() { return !editing || confirm('还有未保存的修改，确定离开？'); }

function newJob() {
  if (!mayLeaveEditor()) return;
  generation++;
  activeId = null; currentJob = null; editing = false; viewArchived = false;
  historySignature = ''; navSignature = '';
  try { localStorage.removeItem('bookbridge-job'); } catch {}
  $('create-form').reset(); selectedFile = null; chooseFile(null); setMode('paste');
  $('char-count').textContent = '0 字'; $('style-hint').textContent = styles.faithful;
  $('glossary-options').open = false;
  $('create-view').hidden = false; $('job-view').hidden = true; $('breadcrumb').textContent = '新建译稿';
  notice(); refreshHistory().catch(() => {});
}
$('new-job').onclick = newJob;

async function refreshHistory() {
  const archived = viewArchived;
  const { jobs } = await api(`/api/jobs?archived=${archived}`);
  if (archived !== viewArchived) return;
  $('library-title').textContent = archived ? '已归档' : '我的译稿';
  $('archive-toggle').textContent = archived ? '返回译稿' : '已归档';
  $('archive-toggle').setAttribute('aria-pressed', String(archived));
  const signature = JSON.stringify([jobs, activeId, archived]);
  if (signature === historySignature) return;
  historySignature = signature;
  $('history').replaceChildren();
  if (!jobs.length) {
    const empty = document.createElement('p'); empty.className = 'history-empty';
    empty.textContent = archived ? '暂时没有归档译稿' : '你的下一本译稿，从这里开始。';
    $('history').append(empty);
  }
  for (const job of jobs) {
    const button = document.createElement('button');
    button.className = `history-item${job.id === activeId ? ' selected' : ''}`;
    const title = document.createElement('span'); title.className = 'history-name'; title.textContent = job.title;
    const meta = document.createElement('span'); meta.className = 'history-meta';
    meta.textContent = labels[job.status] || '已保存';
    button.append(title, meta);
    button.onclick = () => { if (mayLeaveEditor()) openJob(job.id).catch(error => notice(error.message)); };
    $('history').append(button);
  }
}
$('archive-toggle').onclick = () => { viewArchived = !viewArchived; historySignature = ''; refreshHistory().catch(error => notice(error.message)); };

async function openJob(id, restoring = false) {
  const gen = ++generation;
  activeId = id; currentJob = null; chunkIndex = 0; editing = false;
  chunkSignature = ''; navSignature = ''; reviewKey = '';
  try { localStorage.setItem('bookbridge-job', id); } catch {}
  const job = await api(`/api/jobs/${id}`);
  if (gen !== generation) return;
  if (restoring && job.archived) { newJob(); return; }
  $('create-view').hidden = true; $('job-view').hidden = false;
  $('source-output').textContent = ''; $('translation-output').textContent = '正在准备译文，请稍候。';
  $('translation-editor').hidden = true; $('edit-actions').hidden = true; $('translation-output').hidden = false;
  notice(); renderJob(job); await loadChunk(); await refreshHistory();
}

function controlButton(label, action) {
  const button = document.createElement('button'); button.type = 'button'; button.className = 'button secondary small'; button.textContent = label;
  button.onclick = async () => {
    button.disabled = true;
    try { await api(`/api/jobs/${activeId}/${action}`, { method: 'POST' }); await refreshJob(); await refreshHistory(); }
    catch (error) { notice(error.message); button.disabled = false; }
  };
  return button;
}

function renderJob(job) {
  currentJob = job;
  $('job-title').textContent = job.title; $('breadcrumb').textContent = job.title;
  $('job-meta').textContent = `中文译为${job.target === 'en' ? '英语' : '日语'} · ${job.source_chars.toLocaleString()} 字`;
  $('job-status').textContent = job.archived ? '已归档' : labels[job.status] || '已保存';
  $('job-status').className = `status-tag${job.status === 'failed' ? ' warning' : ''}`;
  const percent = job.total ? Math.floor(job.done / job.total * 100) : 0;
  $('progress').value = percent;
  $('progress-label').textContent = `${percent}% · ${['completed', 'completed_with_warnings'].includes(job.status) ? '翻译完成' : '翻译进度'}`;
  const messages = {
    queued: '排到你的书稿时，翻译会自动开始。', running: '正在翻译，译文会陆续显示。',
    paused: '已保存当前进度，随时可以继续。', failed: '已保留完成的内容，可以继续翻译。',
    cancelled: '已停止翻译，完成的内容仍可下载。', completed: '译稿已保存，可以校订或下载。',
    completed_with_warnings: '译稿已保存，部分内容有校对建议。',
  };
  $('progress-text').textContent = job.cancel_requested && job.status === 'running' ? '正在停止，已完成的译文会保留。'
    : job.pause_requested && job.status === 'running' ? '正在暂停，当前进度会保留。' : messages[job.status] || '译稿已保存。';
  $('job-error').hidden = !job.error;
  $('job-error').textContent = job.status === 'paused' ? '翻译暂时暂停了。点击“继续翻译”即可接着完成。' : '这次翻译暂时未能完成，请稍后点击“继续翻译”重试。';
  $('job-controls').replaceChildren();
  if (['queued', 'running'].includes(job.status)) {
    $('job-controls').append(controlButton('暂停', 'pause'), controlButton('停止翻译', 'cancel'));
    if (job.pause_requested || job.cancel_requested) for (const button of $('job-controls').children) button.disabled = true;
  }
  if (['paused', 'failed'].includes(job.status)) $('job-controls').append(controlButton('继续翻译', 'resume'), controlButton('停止翻译', 'cancel'));
  $('translation-language').textContent = job.target === 'en' ? '英语' : '日语';
  for (const format of ['txt', 'bilingual']) {
    const link = $(`export-${format}`); link.setAttribute('aria-disabled', String(job.done === 0));
    if (job.done) { link.href = `/api/jobs/${job.id}/export?format=${format}`; link.tabIndex = 0; }
    else { link.removeAttribute('href'); link.tabIndex = -1; }
  }
  $('download-hint').textContent = job.done === 0 ? '译文准备好后，即可下载。' : job.done < job.total ? '当前仅下载已完成的部分，文件中会保留未完成标记。' : '译文 TXT · 中英对照 Markdown';
  const active = ['queued', 'running'].includes(job.status);
  $('archive-job').hidden = active; $('delete-job').hidden = active;
  $('archive-job').textContent = job.archived ? '移回我的译稿' : '归档译稿';
  $('saved-label').textContent = '译稿已保存';
  renderChunks(job);
}

function renderChunks(job) {
  const signature = JSON.stringify([chunkIndex, job.chunks]);
  if (signature === navSignature) return;
  navSignature = signature;
  const nav = $('chunks'); nav.replaceChildren();
  const page = Math.floor(chunkIndex / pageSize), start = page * pageSize;
  for (const chunk of job.chunks.slice(start, start + pageSize)) {
    const button = document.createElement('button'); button.type = 'button';
    button.className = `chunk-item${chunk.idx === chunkIndex ? ' selected' : ''}`;
    const icon = document.createElement('span'); icon.className = 'chunk-icon';
    icon.textContent = chunk.status === 'done' ? '✓' : chunk.status === 'needs_review' ? '·' : chunk.status === 'failed' ? '!' : '·';
    const title = document.createElement('span'); title.className = 'chunk-label';
    title.textContent = chunk.heading || `第 ${String(chunk.idx + 1).padStart(2, '0')} 节`;
    button.title = title.textContent; button.append(icon, title);
    button.onclick = () => selectChunk(chunk.idx);
    nav.append(button);
  }
  if (job.total > pageSize) {
    const bar = document.createElement('div'); bar.className = 'chunk-page-nav';
    for (const [label, index, disabled] of [['上一页', start - pageSize, page === 0], ['下一页', start + pageSize, start + pageSize >= job.total]]) {
      const button = document.createElement('button'); button.type = 'button'; button.className = 'text-button';
      button.textContent = label; button.disabled = disabled; button.onclick = () => selectChunk(index); bar.append(button);
    }
    nav.append(bar);
  }
}

function selectChunk(index) {
  if (!mayLeaveEditor()) return;
  editing = false; chunkIndex = index; chunkSignature = ''; renderChunks(currentJob);
  loadChunk().catch(error => notice(error.message));
}

function reviewMessage(issue) {
  return ({ numbers: '对照原文核对数字与日期的表达。', glossary: '核对专名是否采用了约定译法。',
    paragraphs: '段落有所调整，可以按阅读习惯校订。', length: '建议检查本节是否翻译完整。',
    unfinished: '本节尚未翻译完整，建议继续翻译。', empty: '本节尚未生成译文。',
    copied_source: '本节仍有未翻译的内容。', untranslated: '本节仍有未翻译的内容。',
    reasoning_leak: '本节译文需要重新整理。', repetition: '建议检查译文中是否有重复内容。' })[issue.code] || '建议对照原文检查本节内容。';
}

async function loadChunk() {
  if (!activeId || !currentJob || editing) return;
  const id = activeId, index = chunkIndex, gen = generation;
  const chunk = await api(`/api/jobs/${id}/chunks/${index}`);
  if (gen !== generation || id !== activeId || index !== chunkIndex || editing) return;
  $('chunk-heading').textContent = chunk.heading || `第 ${index + 1} 节`;
  $('source-output').textContent = chunk.source;
  $('translation-output').textContent = chunk.translation || '这一节的译文还在准备中。';
  $('translation-output').classList.toggle('empty-translation', !chunk.translation);
  $('translation-output').hidden = false; $('translation-editor').hidden = true; $('edit-actions').hidden = true;
  const messages = [...new Set(chunk.issues.map(reviewMessage))];
  $('review-notes').hidden = !messages.length;
  $('review-summary').textContent = `本节有 ${messages.length} 条校对建议`;
  $('issues').textContent = messages.join(' ');
  if (reviewKey !== `${id}/${index}`) $('review-notes').open = false;
  reviewKey = `${id}/${index}`;
  $('edit-button').hidden = !chunk.translation || ['queued', 'running'].includes(currentJob.status);
  $('translation-editor').value = chunk.translation;
  chunkSignature = JSON.stringify(currentJob.chunks[index]);
}

async function refreshJob() {
  if (!activeId) return;
  const id = activeId, gen = generation;
  const job = await api(`/api/jobs/${id}`);
  if (gen !== generation || id !== activeId) return;
  renderJob(job);
  if (!editing && JSON.stringify(job.chunks[chunkIndex]) !== chunkSignature) await loadChunk();
}

$('edit-button').onclick = () => {
  editing = true; $('translation-output').hidden = true; $('translation-editor').hidden = false;
  $('edit-actions').hidden = false; $('edit-button').hidden = true; $('translation-editor').focus();
};
$('discard-edit').onclick = () => { editing = false; chunkSignature = ''; loadChunk().catch(error => notice(error.message)); };
$('save-edit').onclick = async () => {
  $('save-edit').disabled = true;
  try {
    await api(`/api/jobs/${activeId}/chunks/${chunkIndex}`, jsonOptions('PATCH', { translation: $('translation-editor').value }));
    editing = false; chunkSignature = ''; notice(); await refreshJob();
  } catch (error) { notice(error.message); }
  finally { $('save-edit').disabled = false; }
};
$('archive-job').onclick = async () => {
  if (!mayLeaveEditor()) return;
  try {
    const id = activeId, restoring = Boolean(currentJob.archived);
    await api(`/api/jobs/${id}/${restoring ? 'restore' : 'archive'}`, { method: 'POST' });
    editing = false; viewArchived = false; historySignature = '';
    if (restoring) await openJob(id); else newJob();
  } catch (error) { notice(error.message); }
};
$('delete-job').onclick = async () => {
  if (!confirm('原文与译文将一并删除，无法撤销。确定删除这份译稿？')) return;
  try { await api(`/api/jobs/${activeId}`, { method: 'DELETE' }); editing = false; newJob(); }
  catch (error) { notice(error.message); }
};

async function health() {
  try {
    const result = await api('/api/health');
    const ready = result.worker && result.model.ready;
    $('service-status').textContent = ready ? '可以开始翻译' : '翻译暂不可用';
    $('service-status').classList.toggle('ready', ready);
  } catch { $('service-status').textContent = '正在重新连接…'; $('service-status').classList.remove('ready'); }
}
let ticks = 0;
async function poll() {
  try {
    if (activeId && currentJob) await refreshJob();
    if (ticks % 4 === 0) await refreshHistory();
    if (ticks % 7 === 0) await health();
    ticks++;
    if (disconnected) { disconnected = false; notice(); }
  } catch (error) {
    if (error.status === 404 && activeId) { editing = false; newJob(); notice('这份译稿已被删除，可以开始新的翻译。'); }
    else { disconnected = true; notice('连接暂时中断，恢复后将自动继续。'); }
  } finally { setTimeout(poll, 1500); }
}
window.addEventListener('beforeunload', event => { if (editing) { event.preventDefault(); event.returnValue = ''; } });
try {
  const saved = localStorage.getItem('bookbridge-job');
  if (saved) openJob(saved, true).catch(error => {
    if (error.status === 404) newJob(); else notice(error.message);
  });
} catch {}
health(); poll();
