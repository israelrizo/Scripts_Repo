/* Scripts_Repo JMeter Control Center – shared UI helpers (no framework, no build step). */
window.SR = window.SR || {};
(function (SR) {
  const csrf = () => document.querySelector('meta[name="csrf-token"]').content;
  SR.csrf = csrf;
  // translations for the chosen language (base.html → #i18n); {0}, {1}… are replaced by the arguments
  SR.i18n = (() => { try { return JSON.parse(document.getElementById('i18n').textContent); } catch (e) { return {}; } })();
  SR.t = (s, ...args) => (SR.i18n[s] || s).replace(/\{(\d+)\}/g, (m, i) => (args[i] ?? m));

  // a message of the server with a number in it: "CPU at 93 %" is looked up as "CPU at {0} %"
  SR.tr = (s) => { const n = []; const key = String(s).replace(/\d+(?:[.,]\d+)*/g, (m) => `{${n.push(m) - 1}}`); return SR.i18n[key] ? SR.t(key, ...n) : s; };

  SR.getJSON = async (url) => {
    const r = await fetch(url, { headers: { 'X-CSRF-Token': csrf() }, credentials: 'same-origin' });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || r.statusText);
    return body;
  };

  // ---- confirmations & password prompts declared with data-attributes ----
  document.addEventListener('submit', (ev) => {
    const f = ev.target;
    if (f.dataset.confirm && !confirm(f.dataset.confirm)) { ev.preventDefault(); return; }
    if (f.hasAttribute('data-prompt-password')) {
      const p = prompt('New password (min. 10 characters):');
      if (!p) { ev.preventDefault(); return; }
      f.querySelector('input[name=password]').value = p;
    }
  });

  // ---- declarative handlers (no inline JS: the Content-Security-Policy only allows scripts with a nonce) ----
  document.addEventListener('click', (ev) => {
    const c = ev.target.closest('[data-close-dialog]'); if (c) { c.closest('dialog')?.close(); return; }
    const o = ev.target.closest('[data-open-dialog]'); if (o) { document.getElementById(o.dataset.openDialog)?.showModal(); return; }
    const all = ev.target.closest('[data-check-all]');
    if (all) document.querySelectorAll(`input[name="${CSS.escape(all.dataset.checkAll)}"]`).forEach((x) => { x.checked = all.checked; });
  });
  document.addEventListener('change', (ev) => { if (ev.target.matches('[data-autosubmit]')) ev.target.form.requestSubmit ? ev.target.form.requestSubmit() : ev.target.form.submit(); });
  document.addEventListener('input', (ev) => {
    const el = ev.target.closest('[data-preview]'); if (!el) return;
    const out = document.getElementById(el.dataset.preview); if (out) out.textContent = (el.value || '<id>') + (el.dataset.suffix || '');
  });

  // ---- run dialog ----
  document.addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-run-tag]');
    if (!b) return;
    const dlg = document.getElementById('dlg-run');
    dlg.querySelector('#run-tag').value = b.dataset.runTag;
    dlg.querySelector('#run-tag-label').textContent = b.dataset.runTag;
    dlg.querySelector('#run-script').textContent = b.dataset.runScript;
    // Master only unless the engineer asks for the Slaves
    dlg.querySelectorAll('input[name=distributed], input[name=slave]').forEach((c) => { c.checked = false; });
    dlg.showModal();
    runLoad(b.dataset.runTag);
    runReserved(true);
  });

  // ---- run dialog: reservations of other engineers, with the load and the Slaves chosen so far ----
  let reservedAsk = 0;
  const runReserved = async (fresh) => {
    const box = document.getElementById('run-reserved'), dlg = document.getElementById('dlg-run');
    if (!box) return;
    const ask = ++reservedAsk, val = (n) => dlg.querySelector(`[name=${n}]`)?.value || '';
    const q = new URLSearchParams({ tag: val('tag'), props: val('props'), users: val('load_users'), ramp: val('load_ramp'), duration: val('load_duration'),
      slaves: dlg.querySelector('input[name=slave]:checked, input[name=distributed]:checked') ? '1' : '0' });
    if (fresh) { box.hidden = true; q.set('fresh', '1'); }
    try {
      const d = await SR.getJSON(box.dataset.url + '?' + q);
      if (ask !== reservedAsk) return;      // something else was chosen meanwhile
      box.hidden = !d.text; box.className = 'flash ' + (d.level || ''); box.textContent = d.text || '';
    } catch (e) { /* the server checks it again when the test starts */ }
  };
  document.getElementById('dlg-run')?.addEventListener('change', () => runReserved());

  // ---- load of the run: only what the script lets the run choose ----
  let loadCap = null;
  // Stepping Thread Group: the ramp-up is that of each step, and more users are more steps
  const loadSteps = () => {
    const p = document.getElementById('run-load-steps'), s = loadCap && loadCap.steps;
    if (!p) return;
    p.textContent = '';
    if (!s) return;
    const num = (i) => { const e = document.getElementById(i), v = e.value || e.placeholder; return /^\d+$/.test(v) ? Number(v) : NaN; };
    const users = num('load-users'), ramp = num('load-ramp'), hold = num('load-duration');
    p.textContent = SR.t('This script climbs in steps: the ramp-up is that of each step and the duration is the time at full load.');
    if (!s.count || !s.out || s.every === null || s.delay === null || s.out_every === null) return;
    const first = s.first || s.count, rest = Math.max(0, users - first), steps = Math.ceil(rest / s.count);
    const climb = s.delay + steps * (s.every + ramp) + ramp, total = climb + hold + Math.floor(users / s.out) * s.out_every;
    if (Number.isFinite(total)) p.textContent += ' ' + SR.t('With {0} users: about {1} min to reach them all and {2} min in total.', users.toLocaleString(), Math.round(climb / 60), Math.round(total / 60));
  };
  ['load-users', 'load-ramp', 'load-duration'].forEach((i) => document.getElementById(i)?.addEventListener('input', loadSteps));
  const runLoad = async (tag) => {
    const box = document.getElementById('run-load');
    if (!box) return;
    const fields = document.getElementById('run-load-fields'), note = document.getElementById('run-load-note');
    const ids = { users: 'load-users', ramp: 'load-ramp', duration: 'load-duration' };
    loadCap = null; fields.hidden = true; note.className = 'hint'; note.textContent = SR.t('Reading the script…');
    Object.values(ids).forEach((i) => { const e = document.getElementById(i); e.value = ''; e.disabled = true; e.placeholder = ''; });
    let c;
    try { c = await SR.getJSON(box.dataset.url + '?tag=' + encodeURIComponent(tag)); } catch (e) { note.textContent = e.message; return; }
    if (document.getElementById('run-tag').value !== tag) return;   // another tag was opened meanwhile
    loadCap = c; note.replaceChildren(); note.className = '';
    if (c.state === 'ok') {
      fields.hidden = false;
      Object.entries(ids).forEach(([k, i]) => { const e = document.getElementById(i); e.disabled = !c[k]; e.placeholder = c[k] ? c[k].value : SR.t('fixed in the script'); });
      box.querySelector('[data-load=double]').disabled = !Number(c.users.value);
      if (c.partial) { note.className = 'hint'; note.textContent = SR.t('Only the thread groups that read {0} change. The others keep their own load.', Object.keys(ids).filter((k) => c[k]).map((k) => c[k].prop).join(', ')); }
      loadSteps();
      return;
    }
    note.className = 'flash warn';
    note.append(Object.assign(document.createElement('b'), { textContent: SR.t('The users of this script cannot be chosen here:') }), ' ' + SR.tr(c.reason) + '. ');
    if (c.state === 'fixable' && document.getElementById('prepare-load')) {
      const p = Object.assign(document.createElement('button'), { type: 'button', className: 'btn sm', textContent: SR.t('Prepare this script') });
      p.addEventListener('click', () => {
        if (!confirm(SR.t('Change this script so its users can be chosen in each run? A copy of the current file is kept.'))) return;
        const f = document.getElementById('prepare-load'); f.querySelector('[name=script]').value = c.script; f.submit();
      });
      note.append(p);
    }
  };
  document.addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-load]');
    if (!b || !loadCap) return;
    const set = (k, i, v) => { const e = document.getElementById(i); if (loadCap[k]) e.value = v; };
    if (b.dataset.load === 'script') { set('users', 'load-users', ''); set('ramp', 'load-ramp', ''); set('duration', 'load-duration', ''); }
    if (b.dataset.load === 'smoke') { set('users', 'load-users', 5); set('ramp', 'load-ramp', 5); set('duration', 'load-duration', 120); }
    if (b.dataset.load === 'double') { set('users', 'load-users', Number(loadCap.users.value) * 2); set('ramp', 'load-ramp', ''); set('duration', 'load-duration', ''); }
    loadSteps(); runReserved();
  });

  // ---- dashboard status (slaves / influx) ----
  SR.loadStatus = async () => {
    try {
      const s = await SR.getJSON('/api/status');
      const ib = document.getElementById('influx-badge');
      if (ib) { ib.className = 'badge ' + (s.influx.ok ? 'up' : 'down'); ib.textContent = 'InfluxDB ' + SR.t(s.influx.ok ? 'up' : 'down'); ib.title = s.influx.detail; }
      const sb = document.getElementById('servers-badge');
      if (sb) {
        try {
          const a = await SR.getJSON('/api/servers');
          if (a.error) { sb.className = 'badge down'; sb.textContent = SR.t(a.auth ? 'AWS session expired' : 'AWS error'); sb.title = a.error; }
          else {
            const up = a.instances.filter((i) => i.state === 'running' && i.ssm).length;
            sb.className = 'badge ' + (up === a.instances.length ? 'up' : (up ? 'stopped' : 'down'));
            sb.textContent = `Servers ${up}/${a.instances.length} on` + (up && a.auto_off ? ` · auto-off ${a.auto_off}` : '');
          }
        } catch (e) { sb.className = 'badge down'; sb.textContent = SR.t('Servers') + ' ?'; }
      }
      s.slaves.forEach((sl) => {
        const el = document.querySelector(`[data-slave="${CSS.escape(sl.host)}"]`);
        if (el) { el.className = 'badge ' + (sl.up ? 'up' : 'down'); el.textContent = `Slave ${sl.host} ${sl.up ? 'up · ' + sl.ms + ' ms' : 'down'}`; el.title = sl.error || 'jmeter-server RMI port reachable'; }
      });
    } catch (e) { /* ignore */ }
  };

  // ---- run console ----
  const classify = (line) => {
    if (/^###/.test(line)) return 'hl-meta';
    if (/error|exception|fail|refused|not found/i.test(line)) return 'hl-err';
    if (/finaliz|guardados|summary =|end of run|tidying up/i.test(line)) return 'hl-ok';
    return '';
  };
  const fmtElapsed = (s) => [Math.floor(s / 3600), Math.floor(s % 3600 / 60), Math.floor(s % 60)].map((n) => String(n).padStart(2, '0')).join(':');

  SR.followRun = (el) => {
    if (!el) return;
    let offset = 0, done = false;
    const follow = document.getElementById('follow');
    const statusEl = document.getElementById('run-status');
    const tick = async () => {
      try {
        const d = await SR.getJSON(`/api/runs/${el.dataset.run}/log?offset=${offset}`);
        if (d.text) {
          const frag = document.createDocumentFragment();
          d.text.split(/(?<=\n)/).forEach((line) => {
            const span = document.createElement('span');
            const c = classify(line); if (c) span.className = c;
            span.textContent = line; frag.appendChild(span);
          });
          el.appendChild(frag);
          if (follow.checked) el.scrollTop = el.scrollHeight;
        }
        offset = d.offset;
        statusEl.textContent = SR.t(d.status); statusEl.className = 'badge ' + d.status;
        const gt = document.getElementById('guard-text'), g = d.guard;
        if (gt && g && g.state) {
          const gb = document.getElementById('guard-badge');
          gb.className = 'badge ' + ({ ok: 'up', over: 'failed', stopped: 'failed', error: 'stopped' }[g.state] || '');
          const now = g.p95 === undefined ? '' : `p95 ${g.p95.toLocaleString()} ms · ${SR.t('errors')} ${g.err} %`;
          if (g.state === 'error') gt.textContent = SR.t('It is not being watched: {0}', g.problem || '');
          else if (g.state === 'stopped') gt.textContent = SR.t('Over the limit: JMeter is finishing and writing the report.');
          else if (g.state === 'waiting' && g.n < 20) gt.textContent = SR.t('Not being judged: {0} requests in the last 30 s and it needs 20.', g.n);
          else if (g.state === 'over') gt.textContent = `${SR.t('Over the limit for {0} s', g.over_s)} · ${now}`;
          else if (now) gt.textContent = `${gt.dataset.rule} · ${SR.t('now')}: ${now}`;
        }
        if (d.started) document.getElementById('run-elapsed').textContent = fmtElapsed(((d.ended || Date.now() / 1000) - d.started));
        if (!['running', 'starting', 'stopping'].includes(d.status)) {
          done = true;
          if (d.result_dir && d.status === 'finished') {
            const rb = document.getElementById('report-btn');
            if (rb && el.dataset.reportBase) {
              rb.href = el.dataset.reportBase.replace('__RUN__', encodeURIComponent(d.result_dir));
              rb.style.display = '';
            }
          }
          document.querySelectorAll('#run-actions form').forEach((f) => f.remove());
          SR.liveStop && SR.liveStop();
        }
      } catch (e) { /* retry */ }
      if (!done) setTimeout(tick, 1500);
    };
    tick();
  };

  // Read-only console of a test launched by another engineer (the log is read from the Master through SSM)
  SR.followRemote = (runId, live = true) => {   // live = false: a finished test, read its log once
    const el = document.getElementById('console');
    if (!el) return;
    let offset = 0, done = false, fails = 0;
    const follow = document.getElementById('follow');
    const statusEl = document.getElementById('run-status');
    const tick = async () => {
      try {
        const d = await SR.getJSON(`/api/watch/${encodeURIComponent(runId)}/log?offset=${offset}`);
        fails = 0;
        if (d.text) {
          const near = !follow || follow.checked || el.scrollHeight - el.scrollTop - el.clientHeight < 80;
          const frag = document.createDocumentFragment();
          d.text.split(/(?<=\n)/).forEach((line) => {
            const span = document.createElement('span');
            const c = classify(line); if (c) span.className = c;
            span.textContent = line; frag.appendChild(span);
          });
          el.appendChild(frag);
          if (near) el.scrollTop = el.scrollHeight;
        }
        offset = d.offset;
        if (live && statusEl && d.status) {   // a finished test keeps the status of its record
          statusEl.textContent = SR.t(d.status); statusEl.className = 'badge ' + d.status; }
        if (!['running', 'starting', 'stopping'].includes(d.status) && !d.more) { done = true; SR.liveStop && SR.liveStop(); }
      } catch (e) {
        if (!live) done = true;   // Master off or session expired: a finished test is not worth retrying
        if (++fails === (live ? 3 : 1)) {
          const span = document.createElement('span'); span.className = 'hl-meta';
          span.textContent = '### ' + SR.t(live ? 'Cannot read the Master right now: {0}. Retrying…' : 'The console stays on the Master and it cannot be read now: {0}', e.message) + '\n';
          el.appendChild(span);
        }
      }
      if (!done) setTimeout(tick, fails >= 3 ? 30000 : (live ? 4000 : 300));   // each read is an SSM call
    };
    tick();
  };

  // ---- servers check dialog ----
  const td = (text, cls) => { const c = document.createElement('td'); c.textContent = text ?? '—'; if (cls) c.className = cls; return c; };
  async function checkServers(tag) {
    const dlg = document.getElementById('dlg-servers'); if (!dlg) return;
    const body = document.getElementById('srv-body');
    document.getElementById('srv-tag').textContent = tag;
    dlg.dataset.tag = tag;
    body.replaceChildren(Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="6" class="empty">Resolving and connecting…</td>' }));
    if (!dlg.open) dlg.showModal();
    const url = JSON.parse(document.getElementById('servers-url').textContent);
    try {
      const d = await SR.getJSON(`${url}?tag=${encodeURIComponent(tag)}&props=${encodeURIComponent(document.getElementById('srv-props').value)}`);
      document.getElementById('srv-script').textContent = d.script;
      document.getElementById('srv-note').textContent = d.note || '';
      body.replaceChildren();
      if (!d.results.length) body.appendChild(Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="6" class="empty">No HTTP samplers found.</td>' }));
      d.results.forEach((r) => {
        const tr = document.createElement('tr');
        tr.append(td(`${r.protocol}://${r.host}:${r.port}`, (r.ok ? 'ok-dot' : 'bad-dot') + ' mono'), td(r.samplers, 'num'),
          td(r.dns ? r.dns.join(', ') : (r.error || '—'), 'mono'), td(r.tcp_ms != null ? r.tcp_ms + ' ms' : '—', 'num'),
          td(r.tls), td(r.http || (r.ok ? '' : r.error)));
        body.appendChild(tr);
      });
    } catch (e) {
      body.replaceChildren(); const tr = document.createElement('tr'); tr.append(td(e.message)); body.appendChild(tr);
    }
  }
  document.addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-servers-tag]');
    if (b) checkServers(b.dataset.serversTag);
    if (ev.target.id === 'srv-run') checkServers(document.getElementById('dlg-servers').dataset.tag);
  });

  // ---- Jira ticket lookup in the run dialog ----
  const jira = document.getElementById('run-jira');
  if (jira) {
    let timer;
    jira.addEventListener('input', () => {
      clearTimeout(timer);
      const info = document.getElementById('run-jira-info');
      const key = jira.value.trim().toUpperCase();
      if (!/^[A-Z][A-Z0-9_]{0,19}-\d{1,9}$/.test(key)) { info.textContent = SR.t('A comment with the results is added when the run ends.'); return; }
      timer = setTimeout(async () => {
        info.textContent = SR.t('Looking up {0}…', key);
        try { const d = await SR.getJSON('/api/jira/' + key); info.textContent = `✓ ${d.key} · ${d.summary} (${d.status})`; }
        catch (e) { info.textContent = '⚠ ' + e.message; }
      }, 500);
    });
  }

  // ---- shift-left files preview ----
  const slb = document.getElementById('sl-preview');
  if (slb) slb.addEventListener('click', async () => {
    const box = document.getElementById('sl-files');
    box.replaceChildren();
    try {
      const files = await SR.getJSON(slb.dataset.url);
      Object.entries(files).forEach(([name, content]) => {
        const h = document.createElement('h3'); h.className = 'mt';
        h.textContent = name === '_pipelines' ? 'bitbucket-pipelines.yml (only if the repo has none)' : name;
        const pre = document.createElement('pre'); pre.className = 'code'; pre.textContent = content;
        box.append(h, pre);
      });
    } catch (e) { box.textContent = e.message; }
  });

  // ---- servers page: who holds the Master ----
  SR.masterLock = async () => {
    const box = document.getElementById('master-lock'); if (!box) return;
    const t = document.getElementById('lock-text');
    try {
      const d = await SR.getJSON(box.dataset.url);
      if (d.error) t.textContent = 'AWS: ' + d.error;
      else if (Array.isArray(d.active) && d.active.length) {
        const max = d.max_runs || 3;
        t.replaceChildren(document.createTextNode(SR.t('{0}/{1} test slots in use on the Master (one per project):', d.active.length, max)));
        const ul = document.createElement('ul');
        d.active.forEach((a) => { const li = document.createElement('li'); li.textContent = `${a.user} · ${a.tag} · ${a.project || '?'}${a.distributed ? ' · ' + SR.t('using the Slaves') : ''} `;
          const id = document.createElement('a'); id.className = 'mono'; id.href = '/watch/' + encodeURIComponent(a.run); id.textContent = a.run; li.append(' · ' + SR.t('run') + ' ', id);
          if (a.here === false) { const w = document.createElement('a'); w.href = '/watch/' + encodeURIComponent(a.run); w.textContent = SR.t('Watch'); w.className = 'btn sm'; li.append(' ', w); }
          ul.append(li); });
        t.append(ul);
      }
      else if (d.active_error) t.textContent = d.active_error;
      else if (d.instances.some((i) => i.role === 'master' && i.state === 'running' && i.ssm)) t.textContent = '✓ ' + SR.t('The Master is free: 0/{0} test slots in use.', d.max_runs || 3);
      else t.textContent = SR.t('The Master is not running.');
    } catch (e) { t.textContent = e.message; }
  };

  // ---- servers page: reservations, as they are on the Master now ----
  SR.reservations = async () => {
    const box = document.getElementById('reservations'); if (!box) return;
    const note = document.getElementById('res-note');
    try {
      const d = await SR.getJSON(box.dataset.url);
      document.getElementById('res-body').innerHTML = d.html;     // rendered (and escaped) by the server
      note.textContent = d.problem ? SR.t('Last list known here:') + ' ' + d.problem : '';
    } catch (e) { note.textContent = e.message; }
  };

  // ---- run dialog: auto-off notice ----
  const ao = document.getElementById('run-autooff');
  if (ao) SR.getJSON(ao.dataset.url).then((d) => {
    if (d.error) { ao.textContent = '⚠ AWS: ' + d.error; return; }
    const up = d.instances.filter((i) => i.state === 'running' && i.ssm).length;
    let msg = SR.t('Servers: {0}/{1} running.', up, d.instances.length);
    if (d.auto_off && d.auto_off_min != null) {
      const h = Math.floor(d.auto_off_min / 60), m = Math.round(d.auto_off_min % 60);
      msg += ' ' + SR.t('Automatic shutdown at {0} (in {1} h {2} min)', d.auto_off, h, m) + (d.auto_off_min < 90 ? ' — ⚠ ' + SR.t('a long test will be cut.') : '.');
    }
    ao.textContent = msg;
  }).catch(() => {});

  // ---- reports stored on the Master ----
  const rrb = document.getElementById('remote-results-btn');
  if (rrb) rrb.addEventListener('click', async () => {
    const dlg = document.getElementById('dlg-remote'), body = document.getElementById('remote-body');
    body.replaceChildren(Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="3" class="empty"></td>' }));
    body.querySelector('td').textContent = SR.t('Asking the Master…');
    dlg.showModal();
    try {
      const d = await SR.getJSON(rrb.dataset.url);
      body.replaceChildren();
      if (!d.results.length) { const tr = Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="3" class="empty"></td>' }); tr.firstChild.textContent = SR.t('No results on the Master for this project.'); body.appendChild(tr); }
      d.results.forEach((r) => {
        const tr = document.createElement('tr');
        const act = document.createElement('td'); act.className = 'right';
        if (r.local) act.textContent = '✓ ' + SR.t('on this computer');
        else {
          const b = document.createElement('button'); b.type = 'button'; b.className = 'btn sm primary'; b.textContent = SR.t('Fetch');
          b.addEventListener('click', () => { document.getElementById('remote-result').value = r.name; document.getElementById('remote-form').submit(); });
          act.appendChild(b);
        }
        tr.append(td(r.name, 'mono'), td(r.mb + ' MB', 'num'), act);
        body.appendChild(tr);
      });
    } catch (e) { body.replaceChildren(); const tr = document.createElement('tr'); tr.append(td(e.message)); body.appendChild(tr); }
  });

  // ---- New Relic: discover services behind a script ----
  document.addEventListener('click', async (ev) => {
    const b = ev.target.closest('[data-nr-tag]'); if (!b) return;
    const dlg = document.getElementById('dlg-nr'), body = document.getElementById('nr-body');
    document.getElementById('nr-tag').textContent = b.dataset.nrTag;
    document.getElementById('nr-sig').textContent = ''; document.getElementById('nr-note').textContent = '';
    body.replaceChildren(Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="5" class="empty">Querying New Relic…</td>' }));
    dlg.showModal();
    try {
      const url = JSON.parse(document.getElementById('nr-url').textContent);
      const d = await SR.getJSON(`${url}?tag=${encodeURIComponent(b.dataset.nrTag)}`);
      document.getElementById('nr-sig').textContent = `Hosts: ${d.hosts.join(', ') || '—'} · paths: ${d.patterns.join(', ') || '—'}`;
      document.getElementById('nr-note').textContent = d.note || '';
      body.replaceChildren();
      const names = new Set([...d.apps.map((a) => a.name), ...d.pinned]);
      if (!names.size) body.appendChild(Object.assign(document.createElement('tr'), { innerHTML: '<td colspan="5" class="empty">No services found.</td>' }));
      names.forEach((name) => {
        const a = d.apps.find((x) => x.name === name) || { requests: '', matched_by: 'pinned' };
        const tr = document.createElement('tr');
        const pin = document.createElement('td'); const cb = document.createElement('input');
        cb.type = 'checkbox'; cb.name = 'apps'; cb.value = name; cb.checked = d.pinned.includes(name) || (!d.pinned.length && d.apps.indexOf(a) < 3);
        pin.appendChild(cb);
        const link = document.createElement('td');
        if (d.links[name]) { const l = document.createElement('a'); l.href = d.links[name]; l.target = '_blank'; l.rel = 'noopener'; l.textContent = SR.t('Open ↗'); link.appendChild(l); }
        tr.append(pin, td(name, 'mono'), td(a.requests === '' ? '' : Number(a.requests).toLocaleString(), 'num'), td(a.matched_by), link);
        body.appendChild(tr);
      });
    } catch (e) { body.replaceChildren(); const tr = document.createElement('tr'); tr.append(td(e.message)); body.appendChild(tr); }
  });

  // ---- New Relic panel on the run page ----
  const nrp = document.getElementById('nr-panel');
  if (nrp) {
    const box = document.getElementById('nr-body');
    const load = async () => {
      box.textContent = SR.t('Loading…');
      try {
        const d = await SR.getJSON(nrp.dataset.url);
        const apps = Object.entries(d.apps || {});
        if (!apps.length) { box.textContent = SR.t('No APM data for this window.'); return; }
        const tbl = document.createElement('table');
        tbl.innerHTML = '<thead><tr><th>Service</th><th class="num">Requests</th><th class="num">RPM</th><th class="num">Avg ms</th><th class="num">p95 ms</th><th class="num">Error %</th><th class="num">DB ms</th><th class="num">Ext ms</th><th class="num">CPU %</th><th class="num">Mem %</th></tr></thead>';
        const tb = document.createElement('tbody');
        apps.forEach(([name, a]) => {
          const tr = document.createElement('tr');
          const n = document.createElement('td');
          if ((d.links || {})[name]) { const l = document.createElement('a'); l.href = d.links[name]; l.target = '_blank'; l.rel = 'noopener'; l.textContent = name + ' ↗'; n.appendChild(l); } else n.textContent = name;
          tr.append(n, td(Number(a.requests).toLocaleString(), 'num'), td(a.rpm, 'num'), td(a.avg_ms, 'num'), td(a.p95_ms, 'num'),
            td(a.error_pct, 'num' + (a.error_pct > 1 ? ' delta-up' : '')), td(a.db_ms, 'num'), td(a.ext_ms, 'num'),
            td(a.cpu == null ? '—' : `${a.cpu} (${a.cpu_max})`, 'num'), td(a.mem == null ? '—' : a.mem, 'num'));
          tb.appendChild(tr);
          if (a.top && a.top.length) {
            const tr2 = document.createElement('tr'); const c = document.createElement('td'); c.colSpan = 10; c.className = 'hint';
            c.textContent = 'Top transactions: ' + a.top.map((t) => `${t.name} (${t.avg_ms} ms, ${t.error_pct} % err)`).join(' · ')
              + (a.error_classes && a.error_classes.length ? ' · Errors: ' + a.error_classes.map((e) => `${e.class} ×${e.count}`).join(', ') : '');
            tr2.appendChild(c); tb.appendChild(tr2);
          }
        });
        tbl.appendChild(tb);
        const wrap = document.createElement('div'); wrap.className = 'table-wrap'; wrap.appendChild(tbl);
        const note = document.createElement('p'); note.className = 'hint';
        note.textContent = `Services ${d.source === 'pinned' ? 'pinned for this project' : 'discovered from the script endpoints'}.` + (d.errors && d.errors.length ? ' Partial: ' + d.errors.join('; ') : '');
        box.replaceChildren(wrap, note);
      } catch (e) { box.textContent = e.message; }
    };
    document.getElementById('nr-refresh').addEventListener('click', load);
    load();
    if (nrp.dataset.live === '1') setInterval(load, 60000);
  }

  // ---- accessibility: label ↔ control association, names for icon-only controls, dialog names ----
  let auto = 0;
  document.querySelectorAll('.field').forEach((f) => {
    const label = f.querySelector(':scope > label:not(.check)');
    const ctl = f.querySelector(':scope > input:not([type=hidden]), :scope > select, :scope > textarea');
    if (!label || !ctl || label.htmlFor) return;
    if (!ctl.id) ctl.id = 'f' + (++auto) + '-' + (ctl.name || 'field');
    label.htmlFor = ctl.id;
  });
  document.querySelectorAll('button[title], a[title]').forEach((el) => {
    if (!el.getAttribute('aria-label') && (el.textContent.match(/[A-Za-z0-9]/g) || []).length < 3) el.setAttribute('aria-label', el.title);
  });
  document.querySelectorAll('dialog').forEach((d, i) => {
    const head = d.querySelector('.dlg-head');
    if (head && !d.getAttribute('aria-labelledby')) { head.id = head.id || 'dlg-title-' + i; d.setAttribute('aria-labelledby', head.id); }
  });
  document.querySelectorAll('input[type=file]').forEach((f) => { if (!f.getAttribute('aria-label')) f.setAttribute('aria-label', 'Choose files to upload'); });

  // ---- quick run: Ctrl/⌘+K anywhere → type → Enter opens the run dialog ----
  const qd = document.getElementById('dlg-quick');
  if (qd) {
    const q = document.getElementById('quick-q'), list = document.getElementById('quick-list');
    let tags = null, sel = 0, items = [];
    const open = async () => {
      if (!qd.open) qd.showModal();
      q.value = ''; q.focus();
      if (!tags) { try { tags = (await SR.getJSON('/api/tags')).tags; } catch (e) { tags = []; } }
      draw();
    };
    const score = (t, words) => words.every((w) => (t.tag + ' ' + t.project + ' ' + t.script).toLowerCase().includes(w));
    const draw = () => {
      const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
      const rank = (t) => words.filter((w) => t.tag.toLowerCase().includes(w)).length * 10
        + words.filter((w) => t.project.toLowerCase().includes(w)).length * 3 + (t.recent ? 1 : 0);
      items = (tags || []).filter((t) => t.exists && score(t, words)).sort((x, y) => rank(y) - rank(x)).slice(0, 12);
      if (!words.length) items = (tags || []).filter((t) => t.recent).concat((tags || []).filter((t) => !t.recent && t.exists)).slice(0, 12);
      sel = Math.min(sel, Math.max(items.length - 1, 0));
      list.replaceChildren();
      if (!items.length) { const li = document.createElement('li'); li.className = 'q-empty'; li.textContent = SR.t('No matching tag'); list.appendChild(li); }
      items.forEach((t, i) => {
        const li = document.createElement('li'); li.id = 'q-opt-' + i; li.setAttribute('role', 'option');
        li.setAttribute('aria-selected', i === sel ? 'true' : 'false');
        const a = document.createElement('span'); a.className = 'mono'; a.textContent = (t.recent ? '↻ ' : '') + t.tag;
        const b = document.createElement('span'); b.className = 'q-proj'; b.textContent = t.project.replace('-jmeter-framework', '');
        li.append(a, b); li.addEventListener('click', () => go(t)); list.appendChild(li);
      });
      q.setAttribute('aria-activedescendant', items.length ? 'q-opt-' + sel : '');
    };
    const go = (t) => { location.href = `/p/${encodeURIComponent(t.project)}?tab=tags&run=${encodeURIComponent(t.tag)}`; };
    q.addEventListener('input', () => { sel = 0; draw(); });
    q.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown') { sel = Math.min(sel + 1, items.length - 1); draw(); e.preventDefault(); }
      if (e.key === 'ArrowUp') { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
      if (e.key === 'Enter' && items[sel]) { go(items[sel]); e.preventDefault(); }
    });
    document.querySelectorAll('[data-quick-open]').forEach((b) => b.addEventListener('click', open));
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); open(); }
    });
  }
  // ---- open the run dialog directly (quick run / run again links) ----
  const want = new URLSearchParams(location.search).get('run');
  if (want) {
    const btn = [...document.querySelectorAll('[data-run-tag]')].find((b) => b.dataset.runTag === want && !b.disabled);
    if (btn) {
      btn.click();
      const props = new URLSearchParams(location.search).get('props');
      const dlg = document.getElementById('dlg-run');
      if (props && dlg) dlg.querySelector('input[name=props]').value = props;
      const dist = new URLSearchParams(location.search).get('dist') === '1';
      if (dlg) dlg.querySelectorAll('input[name=distributed], input[name=slave]').forEach((c) => { c.checked = dist; });
      const start = dlg && dlg.querySelector('.dlg-foot .btn.primary');
      if (start) setTimeout(() => start.focus(), 50);
    }
  }
})(window.SR);

/* Acceptance-criteria presets (Backend / Middleware / Front end): choosing one fills p95 and error % of its form;
   editing those values by hand switches the preset back to Custom. */
(function () {
  document.querySelectorAll('select[data-crit-preset]').forEach((sel) => {
    const form = sel.form;
    if (!form) return;
    const p95 = form.querySelector('[name="crit_p95"]'), err = form.querySelector('[name="crit_err"]');
    if (!p95 || !err) return;
    let filling = false;
    sel.addEventListener('change', () => {
      const o = sel.selectedOptions[0];
      if (!o || !o.dataset.p95) return;
      filling = true;
      p95.value = o.dataset.p95; err.value = o.dataset.err;
      [p95, err].forEach((el) => el.dispatchEvent(new Event('input', { bubbles: true })));
      filling = false;
    });
    [p95, err].forEach((el) => el.addEventListener('input', () => {
      if (filling) return;
      const o = sel.selectedOptions[0];
      if (o && o.dataset.p95 && (String(p95.value) !== o.dataset.p95 || String(err.value) !== o.dataset.err)) sel.value = '';
    }));
  });
})();

/* Notifications bell: polls /api/notifications, shows the unread count and the latest items; optional desktop
   alerts for items that arrive while the page is open. */
(function (SR) {
  const btn = document.getElementById('notif-btn');
  if (!btn) return;
  const panel = document.getElementById('notif-panel'), list = document.getElementById('notif-list');
  const count = document.getElementById('notif-count');
  let seen = null;
  const when = (ts) => new Date(ts * 1000).toLocaleString([], { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  const render = (d) => {
    count.hidden = !d.unread; count.textContent = d.unread > 99 ? '99+' : d.unread;
    btn.setAttribute('aria-label', `${SR.t('Notifications')}: ${d.unread}`);
    list.replaceChildren();
    if (!d.items.length) { const li = document.createElement('li'); li.className = 'muted'; li.textContent = SR.t('No notifications.'); list.append(li); return; }
    d.items.forEach((n) => {
      const li = document.createElement('li'); li.className = (n.read ? '' : 'unread ') + (n.level || '');
      const a = document.createElement(n.url ? 'a' : 'div'); if (n.url) a.href = n.url;
      const b = document.createElement('b'); b.textContent = n.title;
      const p = document.createElement('div'); p.className = 'hint'; p.textContent = n.body;
      const w = document.createElement('div'); w.className = 'when'; w.textContent = when(n.created);
      a.append(b, p, w); li.append(a); list.append(li);
    });
  };
  const load = async () => {
    try {
      const d = await SR.getJSON('/api/notifications');
      render(d);
      const fresh = d.items.filter((n) => !n.read && seen && !seen.has(n.id));
      if (d.desktop && fresh.length && 'Notification' in window && Notification.permission === 'granted') {
        fresh.slice(0, 3).forEach((n) => { const x = new Notification(n.title, { body: n.body, tag: n.id }); if (n.url) x.onclick = () => { window.focus(); location.href = n.url; }; });
      }
      seen = new Set(d.items.map((n) => n.id));
    } catch (e) { /* signed out or offline: try again later */ }
  };
  const toggle = (open) => { panel.hidden = !open; btn.setAttribute('aria-expanded', open ? 'true' : 'false'); };
  btn.addEventListener('click', (ev) => { ev.stopPropagation(); toggle(panel.hidden); });
  document.addEventListener('click', (ev) => { if (!panel.hidden && !panel.contains(ev.target)) toggle(false); });
  document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape' && !panel.hidden) { toggle(false); btn.focus(); } });
  document.getElementById('notif-read').addEventListener('click', async () => {
    const body = new URLSearchParams({ csrf_token: SR.csrf() });
    await fetch('/api/notifications/read', { method: 'POST', body, headers: { 'X-CSRF-Token': SR.csrf() }, credentials: 'same-origin' });
    load();
  });
  const desk = document.getElementById('notify-desktop');
  if (desk) desk.addEventListener('change', () => { if (desk.checked && 'Notification' in window && Notification.permission === 'default') Notification.requestPermission(); });
  load();
  setInterval(load, 30000);
})(window.SR);

/* Tests other engineers are running on the Master (home, executions, live monitor, schedules). */
(function (SR) {
  const box = document.getElementById('team-live');
  if (!box) return;
  const body = box.querySelector('tbody');
  const cell = (...kids) => { const td = document.createElement('td'); td.append(...kids); return td; };
  const link = (url, text, cls) => Object.assign(document.createElement('a'), { href: url, textContent: text, className: cls });
  let first = true;
  const load = async () => {
    try {
      const others = (await SR.getJSON(box.dataset.url)).runs.filter((r) => !r.here);
      box.hidden = !others.length;
      body.replaceChildren(...others.map((r) => {
        const tr = document.createElement('tr');
        tr.append(cell(link(r.url, r.run, 'mono')), cell(r.project || '?'),
          cell(Object.assign(document.createElement('code'), { textContent: r.tag }), r.distributed ? ' · Slaves' : ''),
          cell(r.user), cell(link(r.url, SR.t('Watch'), 'btn sm primary')));
        return tr;
      }));
    } catch (e) { /* signed out or offline: next round */ }
  };
  load().then(() => { if (first) { first = false; setTimeout(load, 7000); } });   // the first answer may predate the look it starts
  setInterval(load, 20000);
})(window.SR);

/* [data-copy]: copy a link to the clipboard */
document.addEventListener('click', async (ev) => {
  const b = ev.target.closest('[data-copy]');
  if (!b || b.dataset.copied) return;
  const label = [...b.childNodes];   // icon and text, put back afterwards
  try { await navigator.clipboard.writeText(b.dataset.copy); b.dataset.copied = '1'; b.textContent = '✓ ' + window.SR.t('Copied'); }
  catch (e) { window.prompt(window.SR.t('Copy this link:'), b.dataset.copy); return; }
  setTimeout(() => { b.replaceChildren(...label); delete b.dataset.copied; }, 1800);
});

/* Health of the load generators of a run (_health.html) */
(function (SR) {
  const box = document.getElementById('gen-health');
  if (!box) return;
  const list = document.getElementById('gen-nodes'), alertBox = document.getElementById('gen-alert');
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
  // name, label, share of the bar that is used, problem key
  const ROWS = [['cpu', 'CPU', (v) => v], ['mem', 'Memory used', (v) => 100 - v], ['heap', 'Java heap', (v) => v], ['ports', 'Ports in use', (v) => v], ['disk', 'Disk used', (v) => 100 - v]];
  const draw = (d) => {
    box.hidden = !d.nodes.length && box.dataset.live !== '1';
    if (!d.nodes.length) return;
    const bad = d.nodes.filter((n) => n.lasting.length);
    alertBox.className = bad.length ? 'flash error' : '';
    alertBox.textContent = bad.map((n) => `${n.role}: ${n.lasting.map((t) => SR.tr(t)).join(' · ')}`).join(' — ');
    list.replaceChildren(...d.nodes.map((n) => {
      const card = el('div', 'gen'), head = el('div', 'gen-head');
      const st = n.lasting.length ? ['failed', 'saturated'] : Object.keys(n.problems).length ? ['stopped', 'busy'] : ['up', 'healthy'];
      head.append(el('b', '', n.role), el('span', 'badge ' + st[0], SR.t(st[1])));
      card.append(head);
      ROWS.forEach(([k, label, used]) => {
        if (n[k] === undefined) return;
        const v = Math.max(0, Math.min(100, Math.round(used(n[k])))), row = el('div', 'gen-row'), bar = el('div', 'margin'), i = el('i');
        i.style.width = v + '%'; if (n.problems[k]) bar.classList.add('over');
        bar.append(i); row.append(el('span', '', SR.t(label)), el('span', '', v + ' %')); card.append(row, bar);
      });
      card.append(el('div', 'hint', `${SR.t('Network')}: ↓ ${n.rx ?? '—'} · ↑ ${n.tx ?? '—'} Mbit/s${n.steal >= 1 ? ` · ${SR.t('CPU withheld')} ${n.steal} %` : ''}${n.cpu_max !== undefined ? ` · ${SR.t('peak CPU')} ${n.cpu_max} %` : ''}`));
      return card;
    }));
  };
  const load = async () => {
    try { draw(await SR.getJSON(box.dataset.url)); } catch (e) { /* no AWS session: next round */ }
    const st = document.getElementById('run-status');
    if (box.dataset.live === '1' && (!st || /running|starting|stopping/.test(st.className))) setTimeout(load, 15000);
  };
  load();
})(window.SR);
