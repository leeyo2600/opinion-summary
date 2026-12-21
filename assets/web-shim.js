'use strict';
/* PC용 화면(html.js, departments.js)을 고치지 않고 웹에서 쓰기 위한 연결 계층.
   PC 서버의 작업 API(/api/...)를 브라우저 안에서 대신 처리하고, 실제 계산은 /web/...에 나눠 요청한다. */
(() => {
  const realFetch = window.fetch.bind(window);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const DEFAULT = '(기본 키 사용)', MAX = 4_000_000;
  const running = new Map();
  const memory = new Map();  // 저장 공간이 부족해도 현재 화면에서는 계속 쓸 수 있다.
  const store = {
    get(name) {
      if (memory.has(name)) return memory.get(name);
      try { return JSON.parse(sessionStorage.getItem(`law_web.${name}`)); } catch (_) { return null; }
    },
    set(name, value) {
      memory.set(name, value);
      try {
        sessionStorage.removeItem(`law_web.${name}`);
        sessionStorage.setItem(`law_web.${name}`, JSON.stringify(value));
      } catch (_) { /* 용량 초과 */ }
    },
  };
  const reply = (data, status = 200) => new Response(JSON.stringify(data), {status, headers: {'Content-Type': 'application/json'}});
  const userKey = (value) => (value === DEFAULT ? '' : value || '');

  async function call(url, payload) {
    const headers = {'X-CSRF-Token': csrf};
    let body = payload;
    if (!(payload instanceof FormData)) {
      body = await new Response(new Blob([JSON.stringify(payload)]).stream().pipeThrough(new CompressionStream('gzip'))).blob();
      if (body.size > MAX) throw new Error('문서 내용이 웹에서 처리할 수 있는 용량을 넘었습니다. 파일을 나눠 등록해주세요.');
      headers['Content-Type'] = 'application/octet-stream';
    }
    for (let attempt = 0; ; attempt++) {
      let message;
      try {
        const response = await realFetch(url, {method: 'POST', credentials: 'same-origin', headers, body});
        if (response.ok) return response;
        const data = await response.json().catch(() => null);
        if (typeof data?.error === 'string') throw Object.assign(new Error(data.error), {final: true});
        message = `서버 오류(HTTP ${response.status})가 발생했습니다.`;
      } catch (error) {
        if (error.final) throw error;
        message = '서버에 연결하지 못했습니다. 인터넷 연결을 확인해주세요.';
      }
      if (attempt) throw new Error(message);
    }
  }
  const callJson = async (url, payload) => (await call(url, payload)).json();

  const toBase64 = (blob) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
  const toFile = (xlsx, name) => new File([Uint8Array.from(atob(xlsx), (char) => char.charCodeAt(0))], name,
    {type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'});

  /* ---- 작업 ---- */
  const urls = new Map();
  function snapshot(saved) {
    if (!saved) return null;
    const job = {...saved.job};
    if (job.status === 'running') job.elapsed = (Date.now() - saved.started) / 1000;
    if (job.result) {
      if (saved.xlsx && !urls.has(job.id)) urls.set(job.id, URL.createObjectURL(toFile(saved.xlsx, saved.name)));
      job.result = {...job.result, download: saved.xlsx ? urls.get(job.id) : null};
    }
    return job;
  }
  function start(kind, name, work) {
    const saved = {started: Date.now(), name, xlsx: '', job: {
      id: crypto.randomUUID(), status: 'running', connection: {provider: 'bizrouter', label: 'BizRouter', model: 'openai/gpt-6-luna'},
      done: 0, total: 0, message: '작업 준비 중', elapsed: 0, error: '', result: null}};
    running.set(saved.job.id, saved);
    const progress = (done, total, message) => Object.assign(saved.job, {done, total, message});
    (async () => {
      const result = {rows: [], issues: [], total: 0, success: 0, ignored_count: 0};
      try {
        const blob = await work(progress, result);
        if (blob) saved.xlsx = await toBase64(blob);
      } catch (error) {
        result.issues.push({file: kind === 'summary' ? '입력 묶음' : '관련부서 찾기', error: error.message});
      }
      Object.assign(saved.job, {status: 'complete', result, elapsed: (Date.now() - saved.started) / 1000});
      store.set(kind, saved);
    })();
    return reply({job: snapshot(saved)}, 202);
  }
  window.addEventListener('beforeunload', (event) => {
    if ([...running.values()].some((saved) => saved.job.status === 'running')) event.preventDefault();
  });
  document.addEventListener('click', (event) => {
    const link = event.target.closest?.('#download');
    if (!link) return;
    for (const saved of [...running.values(), store.get('summary'), store.get('departments')]) {
      if (saved && urls.get(saved.job.id) === link.href) link.download = saved.name;
    }
  }, true);

  /* ---- ZIP: PC용 unpack과 같은 범위(scope)와 한도를 유지한다 ---- */
  async function unzip(blob) {
    const bytes = new Uint8Array(await blob.arrayBuffer()), view = new DataView(bytes.buffer);
    let end = bytes.length - 22;
    while (end >= 0 && view.getUint32(end, true) !== 0x06054b50) end--;
    if (end < 0) throw new Error('BadZipFile: ZIP 파일을 읽을 수 없습니다.');
    const entries = [];
    let at = view.getUint32(end + 16, true);
    for (let count = view.getUint16(end + 10, true); count > 0; count--) {
      if (at + 46 > bytes.length || view.getUint32(at, true) !== 0x02014b50) throw new Error('BadZipFile: ZIP 목록이 손상되었습니다.');
      const flags = view.getUint16(at + 8, true), nameLength = view.getUint16(at + 28, true);
      const raw = bytes.subarray(at + 46, at + 46 + nameLength);
      let name;
      if (flags & 2048) name = new TextDecoder().decode(raw);
      else {
        try { name = new TextDecoder('euc-kr', {fatal: true}).decode(raw); }
        catch (_) { name = new TextDecoder().decode(raw); }
      }
      const local = view.getUint32(at + 42, true), packed = view.getUint32(at + 20, true), method = view.getUint16(at + 10, true);
      entries.push({name: name.replaceAll('\\', '/'), size: view.getUint32(at + 24, true), span() {
        const from = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
        return [from, from + packed];
      }, async read() {
        if (flags & 1) throw new Error('RuntimeError: 암호가 걸린 파일입니다.');
        if (local + 30 > bytes.length || view.getUint32(local, true) !== 0x04034b50) throw new Error('BadZipFile: 압축 파일이 손상되었습니다.');
        const from = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
        const part = new Blob([bytes.subarray(from, from + packed)]);
        if (method === 0) return part;
        if (method !== 8) throw new Error('NotImplementedError: 지원하지 않는 압축 방식입니다.');
        try { return await new Response(part.stream().pipeThrough(new DecompressionStream('deflate-raw'))).blob(); }
        catch (_) { throw new Error('BadZipFile: 압축 파일이 손상되었습니다.'); }
      }});
      at += 46 + nameLength + view.getUint16(at + 30, true) + view.getUint16(at + 32, true);
    }
    return entries.filter((entry) => !entry.name.endsWith('/'));
  }
  /* ---- 4MB가 넘는 문서: 글자 추출에 쓰지 않는 그림 데이터만 비우고 압축해 보낸다.
     파일 크기와 위치는 그대로 두므로 서버는 PC용과 같은 코드로 본문을 읽는다. ---- */
  async function blankHwpx(bytes, blob) {
    for (const entry of await unzip(blob)) {
      if (!/^Contents\/section\d+\.xml$/.test(entry.name)) bytes.fill(0, ...entry.span());
    }
  }
  function blankHwp(bytes) {
    const view = new DataView(bytes.buffer), u32 = (at) => view.getUint32(at, true);
    if (u32(0) !== 0xe011cfd0) return;
    const size = 1 << view.getUint16(30, true), offset = (sector) => (sector + 1) * size;
    const tables = [], fat = [];
    for (let i = 0; i < 109; i++) tables.push(u32(76 + i * 4));
    for (let next = u32(68), left = u32(72); left > 0 && next < 0xfffffffa; left--) {
      for (let i = 0; i < size / 4 - 1; i++) tables.push(u32(offset(next) + i * 4));
      next = u32(offset(next) + size - 4);
    }
    for (const table of tables) {
      if (table < 0xfffffffa) for (let i = 0; i < size / 4; i++) fat.push(u32(offset(table) + i * 4));
    }
    const chain = (sector) => {
      const found = [];
      for (; sector < fat.length && found.length <= fat.length; sector = fat[sector]) found.push(sector);
      return found;
    };
    const entries = chain(u32(48)).flatMap((sector) => Array.from({length: size / 128}, (_, i) => offset(sector) + i * 128));
    const name = (at) => new TextDecoder('utf-16le').decode(bytes.subarray(at, at + Math.max(0, view.getUint16(at + 64, true) - 2)));
    const root = entries.find((at) => bytes[at + 66] === 1 && name(at) === 'BinData');
    const seen = new Set(), waiting = root === undefined ? [] : [u32(root + 76)];
    while (waiting.length) {
      const id = waiting.pop(), at = entries[id];
      if (at === undefined || seen.has(id)) continue;
      seen.add(id);
      waiting.push(u32(at + 68), u32(at + 72));
      if (bytes[at + 66] !== 2 || u32(at + 120) < u32(56)) continue;
      const sectors = chain(u32(at + 116));
      for (const sector of sectors) bytes.fill(0, offset(sector), offset(sector) + size);
      // 압축된 그림으로 읽어도 오류가 나지 않도록 1바이트짜리 정상 deflate 자료를 둔다.
      if (sectors.length) bytes.set([1, 1, 0, 0xfe, 0xff, 0], offset(sectors[0]));
    }
  }
  function blankPdf(bytes) {
    const text = new TextDecoder('latin1').decode(bytes);  // 한 바이트가 한 글자라 위치가 같다.
    for (const match of text.matchAll(/\/Subtype\s*\/Image(?![A-Za-z])/g)) {
      const head = text.slice(match.index, match.index + 4096).match(/^[^]*?>>\s*stream\r?\n/);
      if (!head || head[0].includes('endobj')) continue;
      const from = match.index + head[0].length, to = text.indexOf('endstream', from) - 2;
      if (to > from) bytes.fill(0, from, to);
    }
  }
  async function pack(name, blob) {
    const original = new Uint8Array(await blob.arrayBuffer());
    let bytes = original.slice();
    try {
      if (/\.hwpx$/i.test(name)) await blankHwpx(bytes, blob);
      else if (/\.hwp$/i.test(name)) blankHwp(bytes);
      else blankPdf(bytes);
    } catch (_) { bytes = original; /* 구조를 모르는 파일은 원본 그대로 보내 서버가 판단한다. */ }
    return new Response(new Blob([bytes]).stream().pipeThrough(new CompressionStream('gzip'))).blob();
  }
  async function unpack(files, issues) {
    const documents = [];
    let used = 0, count = 0;
    const stop = (message) => Object.assign(new Error(message), {stop: true});
    async function visit(name, blob, scope, depth) {
      if (depth > 8 || ++count > 1000) throw stop('압축 깊이 또는 파일 수 한도 초과');
      if (/\.zip$/i.test(name)) {
        for (const entry of await unzip(blob)) {
          const parts = entry.name.split('/').filter((part) => part && part !== '.');
          if (entry.name.startsWith('/') || parts.includes('..') || entry.name.includes(':')) throw stop('안전하지 않은 압축 경로');
          used += entry.size;
          if (used > 250 * 1024 * 1024) throw stop('압축 해제 용량 250MB 초과');
          try { await visit(parts.at(-1), await entry.read(), [...scope, name, ...parts.slice(0, -1)], depth + 1); }
          catch (error) {
            if (error.stop) throw error;
            issues.push({file: [...scope, name, entry.name].join(' / '), error: error.message});
          }
        }
      } else if (/\.(hwp|hwpx|pdf)$/i.test(name)) documents.push({name, blob, scope});
    }
    for (const [index, file] of files.entries()) {
      try { await visit(file.name, file, [/\.zip$/i.test(file.name) ? String(index) : 'loose'], 0); }
      catch (error) {
        if (error.stop) throw error;
        issues.push({file: file.name, error: error.message});
      }
    }
    return documents;
  }

  /* ---- 법령 요약 ---- */
  async function summarize(files, keys, progress, result) {
    const {issues} = result, docs = [], failed = [];
    progress(0, 0, '압축 해제 및 문서 읽기 · 오류 파일은 기록 후 건너뜁니다.');
    const found = await unpack(files, issues);
    for (const [index, doc] of found.entries()) {
      const source = [...doc.scope, doc.name].join(' / ');
      if (/양식|서식/.test(doc.name) && /검토|의견/.test(doc.name)) { result.ignored_count++; continue; }
      progress(0, 0, `문서 읽는 중 (${index + 1} / ${found.length}) · ${doc.name}`);
      let read;
      const packed = doc.blob.size > MAX, blob = packed ? await pack(doc.name, doc.blob) : doc.blob;
      if (blob.size > MAX) read = {issue: '그림을 빼고 압축해도 4MB가 넘어 웹에서 처리할 수 없습니다. 이 파일은 PC용 프로그램으로 처리해주세요.'};
      else {
        const data = new FormData();
        data.append('file', blob, 'document');
        if (packed) data.append('packed', 'gzip');
        data.append('name', doc.name);
        try { read = await callJson('/web/document', data); } catch (error) { read = {issue: error.message}; }
      }
      if (read.kind) docs.push({kind: read.kind, doc: read.doc, name: doc.name, scope: doc.scope});
      else {
        issues.push({file: source, error: read.issue});
        if (/\.pdf$/i.test(doc.name) && !read.unsupported) failed.push(doc.scope);
      }
    }
    const grouped = docs.length ? await callJson('/web/group', {docs, failed_scopes: failed}) : {groups: [], issues: []};
    issues.push(...grouped.issues);
    const groups = grouped.groups;
    result.total = groups.length;
    if (!groups.length && !issues.length) issues.push({file: '입력 묶음', error: '요약할 법안이 없습니다. 빈 양식만 있거나 지원하지 않는 형식인지 확인하세요.'});
    for (const [index, group] of groups.entries()) {
      progress(index, groups.length, group.name);
      try {
        if (group.error) throw new Error(group.error);
        const pending = [];
        for (const unit of group.units) {
          const text = unit.documents.map((number) => `첨부문서: ${docs[number].name}\n${docs[number].doc.lines.join('\n')}`).join('\n\n');
          const {items} = await callJson('/web/summarize', {...keys, law: unit.law, main: unit.main, text});
          let department = '';
          try { ({department} = await callJson('/web/department', {...keys, law: unit.law, items})); }
          catch (error) { issues.push({file: unit.label, error: error.message}); }
          pending.push([unit.label, items.map((item) => `- ${item}`).join('\n'), group.agency, group.deadline, department]);
        }
        result.rows.push(...pending);
        result.success++;
      } catch (error) { issues.push({file: group.name, error: error.message}); }
      progress(index + 1, groups.length, group.name);
    }
    return result.rows.length ? (await call('/web/summary-export', {rows: result.rows})).blob() : null;
  }

  /* ---- 관련부서 찾기 ---- */
  async function findDepartments(prepared, workbook, table, keys, progress, result) {
    const {laws, chunk} = prepared, results = [];
    result.total = laws.length;
    try {
      for (let from = 0; from < laws.length; from += chunk) {
        progress(from, laws.length, from ? laws[from]['법령명'] : `부서 ${prepared.department_count}개 업무기능 분석 중`);
        const {results: part} = await callJson('/web/recommend', {...keys, departments: table, laws: laws.slice(from, from + chunk)});
        for (const entry of part) {
          const law = laws.find((item) => item.row === entry.row);
          results.push({row: entry.row, values: entry.values});
          result.rows.push([law['법령명'], ...entry.values]);
          if (entry.error) result.issues.push({file: `${entry.row}행 ${law['법령명']}`, error: entry.error});
          else result.success++;
        }
      }
    } catch (error) {
      if (!results.length) throw error;
      result.issues.push({file: '관련부서 찾기', error: `${laws.length}건 중 ${results.length}건까지 처리하고 중단했습니다. ${error.message}`});
    }
    const data = new FormData();
    data.append('workbook', workbook);
    data.append('results', JSON.stringify(results));
    return (await call('/web/departments-export', data)).blob();
  }
  async function submitDepartments(form) {
    const summary = store.get('summary'), table = form.get('departments');
    const workbook = form.get('use_summary') ? toFile(summary.xlsx, summary.name) : form.get('workbook');
    if (!/\.xlsx$/i.test(workbook.name)) return reply({error: '법령 요약 엑셀(.xlsx) 파일을 선택해주세요.'}, 400);
    let text = store.get('table')?.text || '';
    if (table) {
      const bytes = await table.arrayBuffer();
      try { text = new TextDecoder('utf-8', {fatal: true}).decode(bytes); }
      catch (_) { text = new TextDecoder('euc-kr').decode(bytes); }
    }
    const csv = new Blob([text]);
    if (workbook.size + csv.size > MAX) return reply({error: '파일 용량을 4MB 이하로 줄여주세요.'}, 400);
    const data = new FormData();
    data.append('workbook', workbook);
    if (text) data.append('departments', csv, 'departments.csv');
    let prepared;
    try { prepared = await callJson('/web/laws', data); } catch (error) { return reply({error: error.message}, 400); }
    if (table) store.set('table', {text, count: prepared.department_count});
    const typed = {api_key: userKey(form.get('api_key')), kure_key: userKey(form.get('kure_key'))};
    store.set('keys', {...store.get('keys'), ...typed});
    const name = form.get('use_summary') ? '관련부서_찾기결과.xlsx' : `${workbook.name.replace(/\.xlsx$/i, '')}_관련부서.xlsx`;
    return start('departments', name, (progress, result) => findDepartments(prepared, workbook, text, {...typed, consent: true}, progress, result));
  }

  window.fetch = async (url, options = {}) => {
    const path = new URL(url, location.href).pathname, post = options.method === 'POST';
    const saved = store.get('keys') || {};
    if (path === '/api/state') return reply({job: snapshot(store.get('summary'))});
    if (path === '/api/credentials' && !post) return reply({api_key: saved.api_key || DEFAULT, law_oc: saved.law_oc || DEFAULT});
    if (path === '/api/credentials') {
      const typed = JSON.parse(options.body);
      store.set('keys', {...saved, api_key: userKey(typed.api_key), law_oc: userKey(typed.law_oc)});
      return reply({saved: true});
    }
    if (path === '/api/jobs' && post) {
      const form = options.body, keys = {api_key: userKey(form.get('api_key')), law_oc: userKey(form.get('law_oc')), consent: true};
      return start('summary', '법령_주요내용_요약.xlsx', (progress, result) => summarize(form.getAll('files'), keys, progress, result));
    }
    if (path === '/api/departments/state') {
      const summary = store.get('summary');
      return reply({api_key: saved.api_key || DEFAULT, kure_key: saved.kure_key || DEFAULT, warning: '',
        department_count: store.get('table')?.count || 131, summary_rows: summary?.xlsx ? summary.job.result.rows.length : 0,
        job: snapshot(store.get('departments'))});
    }
    if (path === '/api/departments/jobs') return submitDepartments(options.body);
    const id = path.match(/^\/api\/jobs\/([^/]+)$/)?.[1];
    if (id) return running.has(id) ? reply({job: snapshot(running.get(id))}) : reply({error: '작업을 찾을 수 없습니다. 화면을 새로고침해주세요.'}, 404);
    return realFetch(url, options);
  };
})();
