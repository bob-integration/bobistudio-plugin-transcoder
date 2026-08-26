// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

window.MXLPlugins = window.MXLPlugins || {};
window.MXLPlugins["transcoder"] = {
  mount(el, vmid, ctx) {
    const toast = (ctx && ctx.toast) || (() => {});
    const inst  = (ctx && ctx.instance) || {};

    /* i18n (catalogue plugin.transcoder.*) — repli sur le français du 2e argument. */
    const T = (k, repli) => {
      const v = window.t ? window.t(k) : k;
      return (v && v !== k) ? v : (repli !== undefined ? repli : k);
    };
    if (window.t) {
      el.querySelectorAll('[data-i18n]').forEach(n => { n.textContent = T(n.dataset.i18n, n.textContent); });
      el.querySelectorAll('[data-i18n-title]').forEach(n => { n.title = T(n.dataset.i18nTitle, n.title); });
      el.querySelectorAll('[data-i18n-aria]').forEach(n => n.setAttribute('aria-label', T(n.dataset.i18nAria, n.getAttribute('aria-label'))));
      el.querySelectorAll('[data-i18n-ph]').forEach(n => { n.placeholder = T(n.dataset.i18nPh, n.placeholder); });
    }

    const api = (path, body) => fetch(`/api/containers/${vmid}/plugin${path}`, {
      method:  body === undefined ? 'GET' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    body === undefined ? undefined : JSON.stringify(body || {}),
    });
    const $ = s => el.querySelector(s);
    const $$ = s => Array.from(el.querySelectorAll(s));

    // ── Onglets ──────────────────────────────────────────────────────────
    function showTab(name) {
      $$('.tc-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
      $$('.tc-panel').forEach(p => p.style.display = p.dataset.panel === name ? '' : 'none');
    }
    $$('.tc-tab').forEach(t => t.onclick = () => showTab(t.dataset.tab));

    // ── Mode ──────────────────────────────────────────────────────────────
    let _mode = 'video';
    function setMode(m) {
      _mode = m;
      $$('.tc-mode-btn').forEach(b => b.classList.toggle('active', b.dataset.mode === m));
      $('.tc-opts-video').style.display  = m === 'video'   ? '' : 'none';
      $('.tc-opts-audio').style.display  = m === 'audio' || m === 'extract' ? '' : 'none';
      $('.tc-opts-slate').style.display  = m === 'slate'   ? '' : 'none';
    }
    $$('.tc-mode-btn').forEach(b => b.onclick = () => setMode(b.dataset.mode));
    setMode('video');

    // ── Résolution custom ─────────────────────────────────────────────────
    function wireResSelect(sel, customDiv) {
      sel.onchange = () => {
        customDiv.style.display = sel.value === 'custom' ? 'flex' : 'none';
      };
    }
    wireResSelect($('.tc-opt-res'), $('.tc-res-custom'));
    wireResSelect($('.tc-fmt-res'), $('.tc-fmt-custom'));

    // ── File browser ──────────────────────────────────────────────────────
    let _browserPath = '';
    let _selectedFile = null;

    async function browseTo(path) {
      _browserPath = path || '';
      try {
        const r = await api(`/browse?path=${encodeURIComponent(_browserPath)}`);
        const d = await r.json();
        renderBrowser(d.items || []);
        $('.tc-browser-path').textContent = '/' + (_browserPath || '');
      } catch(e) {
        $('.tc-browser-list').innerHTML = '<div style="padding:8px 10px;font-size:0.8em;color:var(--status-stopped-fg)">' + T('plugin.transcoder.read_error','Erreur de lecture') + '</div>';
      }
    }

    function renderBrowser(items) {
      const list = $('.tc-browser-list');
      const MEDIA_EXTS = new Set(['.mp4','.mkv','.mov','.mxf','.avi','.ts','.m2ts',
                                   '.mp3','.wav','.aac','.flac','.ogg','.m4a','.opus']);
      list.innerHTML = '';
      if (!items.length) {
        list.innerHTML = '<div style="padding:8px 10px;font-size:0.8em;color:var(--text-muted)">' + T('plugin.transcoder.empty_folder','Dossier vide') + '</div>';
        return;
      }
      items.forEach(item => {
        if (item.type === 'file' && !MEDIA_EXTS.has(item.ext)) return;
        const div = document.createElement('div');
        div.className = 'tc-browser-item';
        if (item.type === 'file' && _selectedFile === (_browserPath ? _browserPath + '/' + item.name : item.name))
          div.classList.add('selected');
        const sz = item.type === 'file' ? fmtSize(item.size) : '';
        div.innerHTML = `<span class="tc-browser-item-icon">${item.type === 'dir' ? '▸' : '·'}</span>
          <span class="tc-browser-item-name">${esc(item.name)}</span>
          <span class="tc-browser-item-size">${sz}</span>`;
        div.onclick = () => {
          const rel = _browserPath ? _browserPath + '/' + item.name : item.name;
          if (item.type === 'dir') { browseTo(rel); return; }
          selectFile(rel, item.name);
        };
        list.appendChild(div);
      });
    }

    function selectFile(rel, name) {
      _selectedFile = rel;
      const sf = $('.tc-selected-file');
      sf.style.display = '';
      $('.tc-selected-name').textContent = name;
      renderBrowser(Array.from($('.tc-browser-list').querySelectorAll('.tc-browser-item')).map(d => ({
        name: d.querySelector('.tc-browser-item-name').textContent,
        type: d.querySelector('.tc-browser-item-icon').textContent === '▸' ? 'dir' : 'file',
        size: 0, ext: ''
      })));
      // Re-render pour mettre à jour la sélection
      browseTo(_browserPath);
    }

    $('.tc-browser-up').onclick = () => {
      const parts = _browserPath.split('/').filter(Boolean);
      parts.pop();
      browseTo(parts.join('/'));
    };
    $('.tc-selected-clear').onclick = () => {
      _selectedFile = null;
      $('.tc-selected-file').style.display = 'none';
      browseTo(_browserPath);
    };

    browseTo('');

    // ── Format du projet ──────────────────────────────────────────────────
    async function loadProjectFormat() {
      try {
        const r = await api('/project_format');
        const fmt = await r.json();
        applyProjectFormat(fmt);
      } catch(e) {}
    }

    function applyProjectFormat(fmt) {
      if (!fmt) return;
      const res = fmt.res || '';
      const resSel = $('.tc-opt-res');
      const known = Array.from(resSel.options).map(o => o.value);
      if (res && known.includes(res)) {
        resSel.value = res;
        $('.tc-res-custom').style.display = 'none';
      } else if (fmt.width && fmt.height) {
        resSel.value = 'custom';
        $('.tc-opt-w').value = fmt.width;
        $('.tc-opt-h').value = fmt.height;
        $('.tc-res-custom').style.display = 'flex';
      }
      if (fmt.fps) $('.tc-opt-fps').value = fmt.fps;
      if (fmt.vcodec) $('.tc-opt-preset').value = fmt.vcodec;
      if (fmt.acodec) $('.tc-opt-audio-preset').value = fmt.acodec;
    }

    const fmtModal = $('.tc-fmt-modal');
    $('.tc-fmt-btn').onclick = async () => {
      // Pré-remplir depuis état actuel
      try {
        const r = await api('/project_format');
        const fmt = await r.json();
        if (fmt.res) $('.tc-fmt-res').value = fmt.res || '';
        if (fmt.fps) $('.tc-fmt-fps').value = fmt.fps || '';
        if (fmt.vcodec) $('.tc-fmt-vcodec').value = fmt.vcodec || 'h264_standard';
        if (fmt.acodec) $('.tc-fmt-acodec').value = fmt.acodec || 'aac_192';
      } catch(e) {}
      fmtModal.style.display = 'flex';
    };
    $('.tc-fmt-cancel').onclick  = () => { fmtModal.style.display = 'none'; };
    $('.tc-fmt-save').onclick    = async () => {
      const res = $('.tc-fmt-res').value;
      let w = 0, h = 0;
      if (res === 'custom') {
        w = parseInt($('.tc-fmt-w').value) || 0;
        h = parseInt($('.tc-fmt-h').value) || 0;
      } else if (res) {
        [w, h] = res.split('x').map(Number);
      }
      const fmt = {
        res: res === 'custom' ? '' : res,
        width: w, height: h,
        fps:    $('.tc-fmt-fps').value,
        vcodec: $('.tc-fmt-vcodec').value,
        acodec: $('.tc-fmt-acodec').value,
      };
      await api('/project_format', fmt);
      applyProjectFormat(fmt);
      fmtModal.style.display = 'none';
      toast(T('plugin.transcoder.fmt_saved','Format du projet enregistré'), 'info');
    };

    loadProjectFormat();

    // ── Soumettre un job ──────────────────────────────────────────────────
    $('.tc-submit').onclick = async () => {
      if (!_selectedFile) { toast(T('plugin.transcoder.pick_source','Sélectionner un fichier source'), 'warning'); return; }
      const params = {};
      const outDir = $('.tc-opt-outdir').value.trim();
      if (outDir) params.output_dir = outDir;

      if (_mode === 'video') {
        params.preset = $('.tc-opt-preset').value;
        const res = $('.tc-opt-res').value;
        if (res === 'custom') {
          params.width  = parseInt($('.tc-opt-w').value) || 0;
          params.height = parseInt($('.tc-opt-h').value) || 0;
        } else if (res) {
          const [w, h] = res.split('x').map(Number);
          params.width = w; params.height = h;
        }
        const fps = $('.tc-opt-fps').value;
        if (fps) params.fps = fps;
      } else if (_mode === 'audio' || _mode === 'extract') {
        params.audio_preset = $('.tc-opt-audio-preset').value;
      } else if (_mode === 'slate') {
        params.text       = $('.tc-opt-slate-text').value.trim();
        params.bg_color   = $('.tc-opt-slate-bg').value.trim() || 'black';
        params.fg_color   = $('.tc-opt-slate-fg').value.trim() || 'white';
        params.font_size  = parseInt($('.tc-opt-slate-size').value) || 72;
        const slateRes = $('.tc-opt-slate-res').value;
        const [sw, sh] = slateRes.split('x').map(Number);
        params.width = sw; params.height = sh;
      }

      const r = await api('/submit', { type: _mode, input: _selectedFile, params });
      const d = await r.json();
      if (d.ok) {
        toast(T('plugin.transcoder.job_created','Job créé (#') + d.id + ')', 'info');
        showTab('queue');
        loadJobs();
      } else {
        toast(d.error || T('plugin.transcoder.error','Erreur'), 'error');
      }
    };

    // ── File d'attente ────────────────────────────────────────────────────
    let _jobsTimer = null;

    async function loadJobs() {
      try {
        const r = await api('/jobs');
        const d = await r.json();
        renderJobs(d.jobs || []);
      } catch(e) {}
    }

    const MODE_LABELS = {
      video: T('plugin.transcoder.m_video','Vidéo → Vidéo'), audio: T('plugin.transcoder.m_audio','Audio → Audio'),
      extract: T('plugin.transcoder.m_extract','Extraire audio'), slate: T('plugin.transcoder.m_slate','Audio → Vidéo')
    };

    function renderJobs(jobs) {
      const tbody = $('.tc-queue-tbody');
      const empty = $('.tc-queue-empty');
      const badge = $('.tc-queue-badge');

      const active = jobs.filter(j => j.status === 'pending' || j.status === 'running').length;
      badge.style.display = active > 0 ? '' : 'none';
      badge.textContent   = active;
      el.dataset.active   = active > 0 ? 'true' : 'false';
      $('.tc-status-label').textContent = active > 0 ? T('plugin.transcoder.jobs_running','{n} job(s) en cours').replace('{n}', active) : T('plugin.transcoder.ready','Prêt');
      const runBadge = $('.tc-running-badge');
      runBadge.style.display = active > 0 ? '' : 'none';
      runBadge.textContent   = active > 0 ? (active + ' actif' + (active > 1 ? 's' : '')) : '';

      if (!jobs.length) { empty.style.display = ''; tbody.innerHTML = ''; return; }
      empty.style.display = 'none';

      tbody.innerHTML = jobs.map(j => {
        const fname = (j.input || '').split('/').pop();
        const pct   = Math.round((j.progress || 0) * 100);
        const dur   = j.completed_at && j.created_at
          ? fmtDur((new Date(j.completed_at) - new Date(j.created_at)) / 1000)
          : (j.status === 'running' ? '…' : '—');
        const errHtml = j.error
          ? `<br><span class="tc-job-error" title="${esc(j.error)}">${esc(j.error.split('\n').pop().slice(0,80))}</span>`
          : '';
        const canCancel = j.status === 'pending' || j.status === 'running';
        return `<tr>
          <td title="${esc(j.input)}" style="font-family:var(--font-mono);font-size:0.78em;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(fname)}</td>
          <td>${esc(MODE_LABELS[j.type] || j.type)}</td>
          <td><div class="tc-progress-bar"><div class="tc-progress-fill" style="width:${pct}%"></div></div></td>
          <td><span class="tc-job-status" data-s="${j.status}">${j.status}</span>${errHtml}</td>
          <td style="font-family:var(--font-mono);font-size:0.78em">${dur}</td>
          <td class="tc-job-actions">
            ${canCancel ? `<button data-action="cancel" data-id="${j.id}" title="Annuler">Annuler</button>` : ''}
            <button data-action="delete" data-id="${j.id}" title="${T('plugin.transcoder.delete','Supprimer')}">×</button>
          </td>
        </tr>`;
      }).join('');

      tbody.querySelectorAll('[data-action]').forEach(btn => {
        btn.onclick = async () => {
          const id = parseInt(btn.dataset.id);
          if (btn.dataset.action === 'cancel') await api('/cancel', { id });
          else await api('/delete_job', { id });
          loadJobs();
        };
      });

      // Polling si jobs actifs
      if (_jobsTimer) clearTimeout(_jobsTimer);
      if (active > 0) _jobsTimer = setTimeout(loadJobs, 2000);
    }

    // ── Watchfolders ──────────────────────────────────────────────────────
    async function loadWatchfolders() {
      try {
        const r = await api('/watchfolders');
        const d = await r.json();
        renderWatchfolders(d.watchfolders || []);
      } catch(e) {}
    }

    function renderWatchfolders(wfs) {
      const list = $('.tc-wf-list');
      if (!wfs.length) {
        list.innerHTML = '<div style="padding:12px 14px;font-size:0.82em;color:var(--text-muted)">' + T('plugin.transcoder.no_wf','Aucun watchfolder configuré') + '</div>';
        return;
      }
      list.innerHTML = wfs.map(w =>
        `<div class="tc-wf-row" data-enabled="${w.enabled ? 'true' : 'false'}" data-id="${w.id}">
          <div class="tc-wf-info">
            <div class="tc-wf-name-txt">${esc(w.name || w.input_dir)}</div>
            <div class="tc-wf-dirs">${esc(w.input_dir)} → ${esc(w.output_dir)}</div>
          </div>
          <span class="tc-wf-op-badge">${esc(MODE_LABELS[w.operation] || w.operation)}</span>
          <button class="tc-wf-toggle" data-action="toggle" data-id="${w.id}">${w.enabled ? 'Actif' : 'Inactif'}</button>
          <button class="tc-wf-del" data-action="delete" data-id="${w.id}" title="${T('plugin.transcoder.delete','Supprimer')}">×</button>
        </div>`
      ).join('');

      list.querySelectorAll('[data-action]').forEach(btn => {
        btn.onclick = async () => {
          const id = parseInt(btn.dataset.id);
          if (btn.dataset.action === 'toggle') await api('/watchfolder/toggle', { id });
          else if (btn.dataset.action === 'delete') {
            if (!confirm(T('plugin.transcoder.del_wf_confirm','Supprimer ce watchfolder ?'))) return;
            await api('/watchfolder/delete', { id });
          }
          loadWatchfolders();
        };
      });
    }

    $('.tc-wf-add-btn').onclick = async () => {
      const inDir  = $('.tc-wf-indir').value.trim();
      const outDir = $('.tc-wf-outdir').value.trim();
      if (!inDir || !outDir) { toast('Dossiers entrant et sortant requis', 'warning'); return; }
      const op      = $('.tc-wf-op').value;
      const preset  = $('.tc-wf-preset').value;
      const delInp  = $('.tc-wf-delete').checked;
      const name    = $('.tc-wf-name').value.trim() || inDir;
      const params  = op === 'video' ? { preset } : { audio_preset: preset };
      const r = await api('/watchfolder/add', {
        name, input_dir: inDir, output_dir: outDir,
        operation: op, params, delete_input: delInp
      });
      const d = await r.json();
      if (d.ok) {
        toast(T('plugin.transcoder.wf_created','Watchfolder créé'), 'info');
        $('.tc-wf-name').value = '';
        $('.tc-wf-indir').value = '';
        $('.tc-wf-outdir').value = '';
        $('.tc-wf-delete').checked = false;
        loadWatchfolders();
      } else { toast(d.error || T('plugin.transcoder.error','Erreur'), 'error'); }
    };

    // ── Utilitaires ───────────────────────────────────────────────────────
    function esc(s) {
      return String(s == null ? '' : s)
        .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
        .replace(/"/g,'&quot;');
    }
    function fmtSize(b) {
      if (!b) return '';
      if (b < 1048576) return (b / 1024).toFixed(0) + ' Ko';
      if (b < 1073741824) return (b / 1048576).toFixed(1) + ' Mo';
      return (b / 1073741824).toFixed(2) + ' Go';
    }
    function fmtDur(s) {
      s = Math.floor(s || 0);
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
      if (h > 0) return `${h}:${String(m).padStart(2,'0')}:${String(sec).padStart(2,'0')}`;
      return `${m}:${String(sec).padStart(2,'0')}`;
    }

    // ── Init ──────────────────────────────────────────────────────────────
    loadJobs();
    loadWatchfolders();
    if (this._timer) clearInterval(this._timer);
    this._timer = setInterval(() => {
      const hasActive = el.dataset.active === 'true';
      if (hasActive) loadJobs();
    }, 5000);
  },

  unmount() {
    if (this._timer) clearInterval(this._timer);
  }
};
