// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

window.MXLPlugins = window.MXLPlugins || {};
window.MXLPlugins["transcoder"] = {
  mount(el, vmid, ctx) {
    const toast = (ctx && ctx.toast) || (() => {});

    /* Nom du média tiré d'un nom de fichier : le code du média (`<base>__<code>.<ext>`, règle du
       2026-10-12) retiré — même expression que app/media_naming.py. */
    // Nom affiché : sans le code du média ni la clé de version (`clip__a1b2c3_h264.mp4` → `clip.mp4`) ;
    // piste Avid et `_proxy` gardés. Même règle que app/media_naming.py.
    const tcMediaName = n => String(n || '').replace(/__(?:[0-9a-f]{8}|[0-9a-f]{6})(?:(_[va]\d{1,3}|_proxy)|_[a-z][a-z0-9]{0,15})?(\.[^./]{1,8})?$/, '$1$2');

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

    // ── Presets : UNE source, le conteneur (/presets) ─────────────────────
    // Les listes étaient recopiées en dur à trois endroits de la page, et dérivaient du
    // script (le formulaire de watchfolder ne proposait que 6 presets sur 11).
    let P = { video: [], audio: [], cadences: [] };
    const presetById = id => P.video.find(p => p.id === id) || P.audio.find(p => p.id === id);

    function fillVideoPresets(sel) {
      const keep = sel.value;
      sel.innerHTML = '';
      const fams = [];
      P.video.forEach(p => { if (!fams.includes(p.family)) fams.push(p.family); });
      fams.forEach(f => {
        const g = document.createElement('optgroup');
        g.label = f;
        P.video.filter(p => p.family === f).forEach(p => g.appendChild(new Option(p.label, p.id)));
        sel.appendChild(g);
      });
      sel.value = keep || 'h264_standard';
    }
    function fillAudioPresets(sel) {
      const keep = sel.value;
      sel.innerHTML = '';
      P.audio.forEach(p => sel.appendChild(new Option(p.label, p.id)));
      sel.value = keep || 'wav_pcm';
    }
    function fillCadences(sel) {
      const keep = sel.value;
      sel.innerHTML = '';
      sel.appendChild(new Option(T('plugin.transcoder.as_source', 'Comme la source'), ''));
      P.cadences.forEach(c => sel.appendChild(new Option(c, c)));
      sel.value = keep || '';
    }

    async function loadPresets() {
      try {
        const r = await api('/presets');
        P = await r.json();
      } catch (e) { return; }
      $$('.tc-vpreset-list').forEach(fillVideoPresets);
      $$('.tc-apreset-list').forEach(fillAudioPresets);
      $$('.tc-cadence-list').forEach(fillCadences);
      fillWfPresets();
      presetHint();
      loadProjectFormat();
    }

    // Ce que garantit le preset choisi (géométrie normative, entrelacé, audio).
    function presetHint() {
      const p = presetById($('.tc-opt-preset').value);
      const h = $('.tc-preset-hint');
      if (!p || !h) return;
      const bits = [];
      if (p.sizes && p.sizes.length) bits.push(T('plugin.transcoder.hint_sizes', 'Géométrie imposée') + ' : ' + p.sizes.join(' / ').replace(/x/g, '×'));
      if (!p.interlace) bits.push(T('plugin.transcoder.hint_progressive', 'progressif seulement — une source entrelacée est désentrelacée'));
      bits.push(p.audio === 'pcm' ? T('plugin.transcoder.hint_pcm', 'audio PCM 24 bits / 48 kHz') : T('plugin.transcoder.hint_aac', 'audio AAC'));
      h.textContent = bits.join(' · ');
    }
    $('.tc-opt-preset').addEventListener('change', presetHint);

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

    // ── File browser (médias du projet, ou dossiers réseau /mnt/ext) ─────
    let _root = 'media';
    let _browserPath = '';
    let _selectedFile = null;      // chemin tel que /submit l'attend
    const MEDIA_EXTS = new Set(['.mp4','.mkv','.mov','.mxf','.avi','.ts','.m2ts',
                                '.mp3','.wav','.aac','.flac','.ogg','.m4a','.opus']);
    const jobPath = rel => _root === 'ext' ? '/mnt/ext/' + rel : rel;

    async function browseTo(path) {
      _browserPath = path || '';
      try {
        const r = await api(`/browse?root=${_root}&path=${encodeURIComponent(_browserPath)}`);
        const d = await r.json();
        $('.tc-root-group').style.display = d.ext_available ? '' : 'none';
        if (!r.ok) throw new Error(d.error || r.status);
        renderBrowser(d.items || []);
        $('.tc-browser-path').textContent = (_root === 'ext' ? '/mnt/ext/' : '/') + (_browserPath || '');
      } catch(e) {
        $('.tc-browser-list').innerHTML = '<div class="tc-browser-msg tc-err">' + esc(T('plugin.transcoder.read_error','Erreur de lecture')) + '</div>';
      }
    }

    function renderBrowser(items) {
      const list = $('.tc-browser-list');
      list.innerHTML = '';
      items = items.filter(i => i.type === 'dir' || MEDIA_EXTS.has(i.ext));
      if (!items.length) {
        list.innerHTML = '<div class="tc-browser-msg">' + esc(T('plugin.transcoder.empty_folder','Dossier vide')) + '</div>';
        return;
      }
      items.forEach(item => {
        const rel = _browserPath ? _browserPath + '/' + item.name : item.name;
        const div = document.createElement('div');
        div.className = 'tc-browser-item';
        if (item.type === 'file' && _selectedFile === jobPath(rel)) div.classList.add('selected');
        div.innerHTML = `<span class="tc-browser-item-icon">${item.type === 'dir' ? '▸' : '·'}</span>
          <span class="tc-browser-item-name">${esc(item.name)}</span>
          <span class="tc-browser-item-size">${item.type === 'file' ? fmtSize(item.size) : ''}</span>`;
        div.onclick = () => {
          if (item.type === 'dir') { browseTo(rel); return; }
          selectFile(jobPath(rel), item.name);
          list.querySelectorAll('.tc-browser-item').forEach(n => n.classList.remove('selected'));
          div.classList.add('selected');
        };
        list.appendChild(div);
      });
    }

    function selectFile(path, name) {
      _selectedFile = path;
      $('.tc-selected-file').style.display = '';
      $('.tc-selected-name').textContent = name;
      probe(path);
    }

    $$('.tc-root-btn').forEach(b => b.onclick = () => {
      _root = b.dataset.root;
      $$('.tc-root-btn').forEach(x => x.classList.toggle('active', x === b));
      browseTo('');
    });
    $('.tc-browser-up').onclick = () => {
      const parts = _browserPath.split('/').filter(Boolean);
      parts.pop();
      browseTo(parts.join('/'));
    };
    $('.tc-selected-clear').onclick = () => {
      _selectedFile = null;
      $('.tc-selected-file').style.display = 'none';
      $('.tc-src-info').style.display = 'none';
      browseTo(_browserPath);
    };

    // ── Fiche technique de la source (/probe) ─────────────────────────────
    let _probeSeq = 0;
    async function probe(path) {
      const box = $('.tc-src-info');
      const seq = ++_probeSeq;
      box.style.display = '';
      box.innerHTML = '<span class="tc-muted">' + esc(T('plugin.transcoder.analysing', 'Analyse…')) + '</span>';
      try {
        const r = await api(`/probe?detect=1&path=${encodeURIComponent(path)}`);
        const d = await r.json();
        if (seq !== _probeSeq) return;
        if (!r.ok) throw new Error(d.error || r.status);
        box.innerHTML = renderProbe(d);
      } catch (e) {
        if (seq !== _probeSeq) return;
        box.innerHTML = '<span class="tc-err">' + esc(T('plugin.transcoder.probe_error', 'Analyse impossible')) + ' : ' + esc(e.message) + '</span>';
      }
    }

    function scanLabel(v) {
      if (!v.scan) return T('plugin.transcoder.scan_unknown', 'balayage inconnu');
      const s = v.scan === 'p' ? T('plugin.transcoder.scan_p', 'Progressif')
              : v.scan === 'tff' ? T('plugin.transcoder.scan_tff', 'Entrelacé, trame haute d\'abord')
              : T('plugin.transcoder.scan_bff', 'Entrelacé, trame basse d\'abord');
      return v.scan_detected ? s + ' (' + T('plugin.transcoder.detected', 'détecté') + ')' : s;
    }
    function renderProbe(d) {
      const rows = [];
      rows.push([T('plugin.transcoder.container', 'Conteneur'),
                 [d.container ? esc(d.container) : '', d.duration ? fmtDur(d.duration) : '', fmtSize(d.size)].filter(Boolean).join(' · ')]);
      const v = d.video;
      if (v) {
        const fps = v.fps ? (Math.round(v.fps * 1000) / 1000) + ' i/s' : '?';
        rows.push([T('plugin.transcoder.video', 'Vidéo'),
                   `${esc(v.codec)}${v.profile ? ' ' + esc(v.profile) : ''} · ${v.width}×${v.height} · ${fps} · ${esc(scanLabel(v))}${v.pix_fmt ? ' · ' + esc(v.pix_fmt) : ''}`]);
      } else {
        rows.push([T('plugin.transcoder.video', 'Vidéo'), T('plugin.transcoder.none', 'aucune')]);
      }
      const a = d.audio || [];
      if (a.length) {
        const ch = a.reduce((s, x) => s + (x.channels || 0), 0);
        const groups = {};
        a.forEach(x => {
          const k = `${x.codec} ${x.channels} ch ${x.sample_rate / 1000} kHz${x.bits ? ' ' + x.bits + ' b' : ''}`;
          groups[k] = (groups[k] || 0) + 1;
        });
        rows.push([T('plugin.transcoder.audio', 'Audio'),
                   `${a.length} ${T('plugin.transcoder.tracks', 'piste(s)')} / ${ch} ${T('plugin.transcoder.channels', 'canaux')} — `
                   + Object.entries(groups).map(([k, n]) => (n > 1 ? n + ' × ' : '') + esc(k)).join(', ')]);
      } else {
        rows.push([T('plugin.transcoder.audio', 'Audio'), T('plugin.transcoder.none_audio', 'aucun')]);
      }
      return rows.map(([k, v]) => `<div class="tc-src-row"><span class="tc-src-k">${esc(k)}</span><span>${v}</span></div>`).join('');
    }

    // ── Format du projet ──────────────────────────────────────────────────
    async function loadProjectFormat() {
      try {
        const r = await api('/project_format');
        applyProjectFormat(await r.json());
      } catch(e) {}
    }

    // Ancien format (< 0.6.0) : `fps` seul. Converti en cadence progressive.
    const fmtCadence = fmt => fmt.cadence || (fmt.fps ? fmt.fps + 'p' : '');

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
      const cad = fmtCadence(fmt);
      if (cad && P.cadences.includes(cad)) $('.tc-opt-cadence').value = cad;
      if (fmt.vcodec && presetById(fmt.vcodec)) $('.tc-opt-preset').value = fmt.vcodec;
      if (fmt.acodec && presetById(fmt.acodec)) $('.tc-opt-audio-preset').value = fmt.acodec;
      if (fmt.loudness !== undefined) $('.tc-opt-loudness').checked = !!fmt.loudness;
      presetHint();
    }

    const fmtModal = $('.tc-fmt-modal');
    $('.tc-fmt-btn').onclick = async () => {
      try {
        const r = await api('/project_format');
        const fmt = await r.json();
        $('.tc-fmt-res').value = fmt.res || '';
        $('.tc-fmt-cadence').value = fmtCadence(fmt);
        if (fmt.vcodec && presetById(fmt.vcodec)) $('.tc-fmt-vcodec').value = fmt.vcodec;
        if (fmt.acodec && presetById(fmt.acodec)) $('.tc-fmt-acodec').value = fmt.acodec;
        $('.tc-fmt-loudness').checked = !!fmt.loudness;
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
        cadence:  $('.tc-fmt-cadence').value,
        vcodec:   $('.tc-fmt-vcodec').value,
        acodec:   $('.tc-fmt-acodec').value,
        loudness: $('.tc-fmt-loudness').checked,
      };
      await api('/project_format', fmt);
      applyProjectFormat(fmt);
      fmtModal.style.display = 'none';
      toast(T('plugin.transcoder.fmt_saved','Format du projet enregistré'), 'info');
    };

    // ── Soumettre un job ──────────────────────────────────────────────────
    $('.tc-submit').onclick = async () => {
      if (!_selectedFile) { toast(T('plugin.transcoder.pick_source','Sélectionner un fichier source'), 'warning'); return; }
      const params = {};
      const outDir = $('.tc-opt-outdir').value.trim();
      if (outDir) params.output_dir = outDir;
      const ver = $('.tc-opt-version').value.trim().toLowerCase();
      if (ver) params.version = ver;
      params.audio = $('.tc-opt-audio-layout').value;
      if ($('.tc-opt-loudness').checked) params.loudness = true;
      const tin = $('.tc-opt-in').value.trim(), tout = $('.tc-opt-out').value.trim();
      if (tin) params.in_point = tin;
      if (tout) params.out_point = tout;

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
        const cad = $('.tc-opt-cadence').value;
        if (cad) params.cadence = cad;
        const scan = $('.tc-opt-src-scan').value;
        if (scan !== 'auto') params.src_scan = scan;
      } else if (_mode === 'audio' || _mode === 'extract') {
        params.audio_preset = $('.tc-opt-audio-preset').value;
      } else if (_mode === 'slate') {
        params.text       = $('.tc-opt-slate-text').value.trim();
        params.bg_color   = $('.tc-opt-slate-bg').value.trim() || 'black';
        params.fg_color   = $('.tc-opt-slate-fg').value.trim() || 'white';
        params.font_size  = parseInt($('.tc-opt-slate-size').value) || 72;
        const [sw, sh] = $('.tc-opt-slate-res').value.split('x').map(Number);
        params.width = sw; params.height = sh;
      }

      params.priority = $('.tc-opt-priority').value;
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
    const PRIOS = [['urgent', 20], ['high', 10], ['normal', 0], ['low', -10]];
    const PRIO_LABEL = {
      20: T('plugin.transcoder.prio_urgent', 'Urgente'), 10: T('plugin.transcoder.prio_high', 'Haute'),
      0: T('plugin.transcoder.prio_normal', 'Normale'), [-10]: T('plugin.transcoder.prio_low', 'Basse'),
    };
    function fillPrios(sel) {
      sel.innerHTML = '';
      PRIOS.forEach(([k, v]) => sel.appendChild(new Option(PRIO_LABEL[v], k)));
      sel.value = 'normal';
    }
    $$('.tc-prio-list').forEach(fillPrios);

    const MODE_LABELS = {
      video: T('plugin.transcoder.m_video','Vidéo → Vidéo'), audio: T('plugin.transcoder.m_audio','Audio → Audio'),
      extract: T('plugin.transcoder.m_extract','Extraire audio'), slate: T('plugin.transcoder.m_slate','Audio → Vidéo'),
      storyboard: T('plugin.transcoder.m_storyboard','Planche d\'images (base des médias)')
    };
    const STATUS_LABELS = {
      pending: T('plugin.transcoder.st_pending', 'en attente'), running: T('plugin.transcoder.st_running', 'en cours'),
      done: T('plugin.transcoder.st_done', 'terminé'), failed: T('plugin.transcoder.st_failed', 'échec'),
      cancelled: T('plugin.transcoder.st_cancelled', 'annulé'),
    };
    const PHASES = {
      analyse:  T('plugin.transcoder.phase_probe', 'analyse'),
      loudness: T('plugin.transcoder.phase_loudness', 'mesure loudness'),
      encodage: T('plugin.transcoder.phase_encode', 'encodage'),
    };

    const Q = { status: '', type: '', q: '', limit: 200 };
    const _open = new Set();          // jobs dont le détail est déplié (survit au rafraîchissement)
    // Sections repliables du détail (journal, commande) : état choisi par l'utilisateur, par job —
    // le rafraîchissement périodique refait le HTML et les refermait aussitôt (signalé le 2026-10-12).
    const _dsecOpen = new Map();      // `${id}:log|cmd` → true/false
    const dsecOpen = (id, k, dflt) => _dsecOpen.has(id + ':' + k) ? _dsecOpen.get(id + ':' + k) : dflt;
    const _details = {};              // id → dernier /job reçu
    let _jobsTimer = null, _limit = 1, _lastJobs = [], _alive = true;

    // Une erreur ici s'AFFICHE : avalée par un `catch(e) {}`, elle a laissé la file vide et
    // l'en-tête sur « Prêt » pendant des semaines, sans le moindre indice.
    function showLoadError(sel, e) {
      const n = $(sel);
      if (!n) return;
      n.style.display = '';
      n.innerHTML = '<span class="tc-err">' + esc(T('plugin.transcoder.load_error', 'Chargement impossible')) + ' : ' + esc(e && e.message || e) + '</span>';
    }

    async function loadJobs() {
      if (_jobsTimer) { clearTimeout(_jobsTimer); _jobsTimer = null; }
      let active = 0;
      try {
        const qs = new URLSearchParams({ limit: Q.limit });
        if (Q.status) qs.set('status', Q.status);
        if (Q.type) qs.set('type', Q.type);
        if (Q.q) qs.set('q', Q.q);
        const r = await api('/jobs?' + qs);
        const d = await r.json();
        if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
        active = (d.counts.running || 0) + (d.counts.pending || 0);
        renderHeader(d);
        renderJobs(d);
        loadFarmWait();
        await Promise.all(Array.from(_open).map(loadDetail));
      } catch(e) {
        console.error('transcoder /jobs', e);
        showLoadError('.tc-queue-empty', e);
      }
      // Actif : suivi serré. Au repos : un watchfolder peut créer un job à tout moment.
      // Un seul minuteur, même si deux chargements se chevauchent ; aucun après démontage.
      if (_jobsTimer) clearTimeout(_jobsTimer);
      _jobsTimer = _alive ? setTimeout(loadJobs, active > 0 ? 2000 : 8000) : null;
    }

    // ── Travaux de la FERME en attente (orchestrateur, pas le conteneur) ──
    // La ferme ne confie un travail à ce transcoder que lorsqu'il a une place libre : tant qu'ils
    // attendent dans la file commune, ils n'apparaissent pas ici — d'où cette ligne. Affichée
    // seulement si ce transcoder est inscrit et que des travaux attendent ; rien sans la permission
    // « gestion des médias » (403), rien en page publique (API privée de l'orchestrateur).
    let _farmAt = 0;
    async function loadFarmWait(force) {
      const box = $('.tc-farm-wait');
      if (!box || (ctx && ctx.base)) return;
      if (!force && Date.now() - _farmAt < 7000) return;
      _farmAt = Date.now();
      const hide = () => { box.hidden = true; box.innerHTML = ''; };
      try {
        const rs = await fetch('/api/transcode-farm/state');
        if (!rs.ok) return hide();
        const me = ((await rs.json()).members || []).find(m => +m.vmid === +vmid);
        if (!me || !me.member) return hide();
        const rj = await fetch('/api/transcode-farm/jobs?status=pending&limit=1');
        if (!rj.ok) return hide();
        const n = ((await rj.json()).counts || {}).pending || 0;
        if (!n) return hide();
        const help = T('plugin.transcoder.farm_wait_help', 'Travaux en attente dans la file commune de la ferme de transcodage. La ferme n\'en confie un à ce transcoder que lorsqu\'il a une place libre (jobs simultanés) : ils n\'entrent dans cette file qu\'à ce moment-là.');
        box.title = help;
        box.innerHTML = `<span><strong>${esc((n === 1 ? T('plugin.transcoder.farm_wait_1', '1 travail de la ferme en attente')
            : T('plugin.transcoder.farm_wait_n', '{n} travaux de la ferme en attente')).replace('{n}', n))}</strong></span>
          <a class="tc-farm-link" href="/medias#farm">${esc(T('plugin.transcoder.farm_wait_link', 'Voir la ferme'))}</a>`;
        box.hidden = false;
        // Sur la page Médias, l'onglet « Ferme de transcodage » est à côté : on y bascule sans recharger.
        box.querySelector('.tc-farm-link').onclick = e => {
          if (window.mediasMode && document.getElementById('medias-mode-farm')) {
            e.preventDefault(); window.mediasMode('farm'); window.scrollTo(0, 0);
          }
        };
      } catch (e) { hide(); }
    }

    function renderHeader(d) {
      const c = d.counts || {};
      const running = c.running || 0, pending = c.pending || 0;
      _limit = d.max_concurrent || 1;
      const root = $('.tc-ctl');
      root.dataset.active = running + pending > 0 ? 'true' : 'false';
      $('.tc-status-label').textContent = running + pending > 0
        ? T('plugin.transcoder.hdr_busy', '{r} en cours · {p} en attente').replace('{r}', running).replace('{p}', pending)
        : T('plugin.transcoder.ready', 'Prêt');
      const rb = $('.tc-running-badge');
      rb.style.display = '';
      rb.textContent = T('plugin.transcoder.hdr_slots', '{r}/{n} simultanés').replace('{r}', running).replace('{n}', _limit);
      const badge = $('.tc-queue-badge');
      badge.style.display = running + pending > 0 ? '' : 'none';
      badge.textContent = running + pending;
      const inp = $('.tc-q-conc-input');
      inp.max = d.pool_max || 8;
      if (document.activeElement !== inp) inp.value = _limit;
      $('.tc-q-cpu').textContent = d.usable_cpus
        ? T('plugin.transcoder.cpu_share', '{c} cœurs · {t} par job').replace('{c}', d.usable_cpus).replace('{t}', d.threads_per_job)
        : '';
      const all = Object.values(c).reduce((a, b) => a + b, 0);
      const n = { all, active: running + pending, done: c.done || 0, failed: c.failed || 0, cancelled: c.cancelled || 0 };
      $$('.tc-q-n').forEach(x => { x.textContent = n[x.dataset.n] ? n[x.dataset.n] : ''; });
    }

    function runDuration(j) {
      if (!j.started_at) return j.status === 'pending' ? '—' : '';
      const end = j.completed_at ? new Date(j.completed_at) : new Date();
      return fmtDur((end - new Date(j.started_at)) / 1000);
    }

    function progressCell(j) {
      const pct = Math.round((j.progress || 0) * 100);
      let txt = '';
      if (j.status === 'running') {
        const lv = j.live || {};
        txt = pct + ' %' + (lv.eta_s != null ? ' · ' + T('plugin.transcoder.eta', 'reste') + ' ' + fmtDur(lv.eta_s) : '')
            + (lv.speed ? ' · ×' + lv.speed.toFixed(2) : '');
      } else if (j.status === 'pending') {
        txt = j.queue_pos ? T('plugin.transcoder.queue_pos', 'n° {n} dans la file').replace('{n}', j.queue_pos) : '';
      } else if (j.status === 'done') {
        txt = '100 %';
      }
      return `<div class="tc-progress-bar"><div class="tc-progress-fill" data-s="${esc(j.status)}" style="width:${j.status === 'done' ? 100 : pct}%"></div></div>`
           + (txt ? `<div class="tc-progress-txt">${esc(txt)}</div>` : '');
    }

    function prioCell(j) {
      const v = j.priority || 0;
      if (j.status !== 'pending') return `<span class="tc-prio" data-p="${v}">${esc(PRIO_LABEL[v] || v)}</span>`;
      return `<select class="tc-prio-sel" data-id="${j.id}" data-p="${v}">`
           + PRIOS.map(([k, n]) => `<option value="${k}"${n === v ? ' selected' : ''}>${esc(PRIO_LABEL[n])}</option>`).join('')
           + '</select>';
    }

    function renderJobs(d) {
      const jobs = d.jobs || [];
      _lastJobs = jobs;
      const tbody = $('.tc-queue-tbody');
      const empty = $('.tc-queue-empty');
      if (!jobs.length) {
        empty.style.display = '';
        empty.textContent = (Q.status || Q.type || Q.q)
          ? T('plugin.transcoder.no_match', 'Aucun job ne correspond aux filtres')
          : T('plugin.transcoder.no_job', 'Aucun job');
        tbody.innerHTML = '';
      } else {
        empty.style.display = 'none';
      }
      const more = $('.tc-q-more');
      more.style.display = d.total > jobs.length ? '' : 'none';
      more.textContent = T('plugin.transcoder.q_more', '{n} sur {t} affichés — affiner la recherche')
        .replace('{n}', jobs.length).replace('{t}', d.total);
      if (!jobs.length) return;

      tbody.innerHTML = jobs.map(j => {
        // Nom AFFICHÉ = nom du média, sans son code (`<base>__<code>.<ext>`) ; le chemin complet en infobulle.
        const fname = tcMediaName((j.input || '').split('/').pop());
        const oname = tcMediaName((j.output || '').split('/').pop());
        const p = j.params || {};
        const pr = presetById(p.preset || p.audio_preset);
        const notes = ((j.info || {}).notes || []).length;
        const isOpen = _open.has(j.id);
        const canCancel = j.status === 'pending' || j.status === 'running';
        const canRetry = ['done', 'failed', 'cancelled'].includes(j.status);
        const phase = j.status === 'running' && j.phase ? `<div class="tc-muted">${esc(PHASES[j.phase] || j.phase)}</div>` : '';
        const err = j.status === 'failed' && j.error ? `<div class="tc-job-error">${esc(j.error.split('\n').pop().slice(0, 140))}</div>` : '';
        return `<tr class="tc-job-row${isOpen ? ' open' : ''}" data-id="${j.id}" aria-expanded="${isOpen}">
          <td class="tc-col-n"><span class="tc-caret">${isOpen ? '▾' : '▸'}</span>${j.id}</td>
          <td class="tc-job-file" title="${esc(j.input)} → ${esc(j.output)}">${esc(fname)}<div class="tc-muted">→ ${esc(oname)}${notes ? ` <span class="tc-note" title="${esc(T('plugin.transcoder.notes_title', 'Écarts à la demande — voir le détail'))}">⚠ ${notes}</span>` : ''}</div>${err}</td>
          <td>${esc(MODE_LABELS[j.type] || j.type)}${pr ? `<div class="tc-muted">${esc(pr.label)}</div>` : ''}</td>
          <td>${prioCell(j)}</td>
          <td class="tc-col-progress">${progressCell(j)}</td>
          <td><span class="tc-job-status" data-s="${esc(j.status)}">${esc(STATUS_LABELS[j.status] || j.status)}</span>${phase}</td>
          <td class="tc-mono">${runDuration(j)}</td>
          <td><div class="tc-job-actions">
            ${canCancel ? `<button data-action="cancel" data-id="${j.id}">${esc(T('plugin.transcoder.cancel','Annuler'))}</button>` : ''}
            ${canRetry ? `<button data-action="retry" data-id="${j.id}" title="${esc(T('plugin.transcoder.retry_help','Remettre ce job en file'))}">${esc(T('plugin.transcoder.retry','Relancer'))}</button>` : ''}
            ${j.status !== 'running' ? `<button data-action="delete" data-id="${j.id}" title="${esc(T('plugin.transcoder.delete','Supprimer'))}" aria-label="${esc(T('plugin.transcoder.delete','Supprimer'))}">×</button>` : ''}
          </div></td>
        </tr>${isOpen ? `<tr class="tc-detail-row" data-for="${j.id}"><td colspan="8"><div class="tc-detail">${_details[j.id] ? renderDetail(_details[j.id]) : '<span class="tc-muted">' + esc(T('plugin.transcoder.loading', 'Chargement…')) + '</span>'}</div></td></tr>` : ''}`;
      }).join('');
    }

    // Délégation : la table est reconstruite à chaque rafraîchissement.
    $('.tc-queue-tbody').addEventListener('click', async ev => {
      const btn = ev.target.closest('[data-action]');
      if (btn) {
        ev.stopPropagation();
        const id = parseInt(btn.dataset.id);
        const act = btn.dataset.action;
        if (act === 'cancel') await api('/cancel', { id });
        else if (act === 'retry') await api('/retry', { id });
        else if (act === 'delete') { await api('/delete_job', { id }); _open.delete(id); }
        else if (act === 'copy') { try { await navigator.clipboard.writeText(btn.dataset.text || ''); toast(T('plugin.transcoder.copied', 'Copié'), 'info'); } catch (e) {} return; }
        loadJobs();
        return;
      }
      if (ev.target.closest('select, a, input, summary, .tc-detail')) return;
      const row = ev.target.closest('.tc-job-row');
      if (!row) return;
      const id = parseInt(row.dataset.id);
      if (_open.has(id)) _open.delete(id); else { _open.add(id); loadDetail(id); }
      renderJobs({ jobs: _lastJobs, total: _lastJobs.length });
    });
    // `toggle` ne remonte pas : écouté en capture. Retient l'état voulu pour le prochain rendu.
    $('.tc-queue-tbody').addEventListener('toggle', ev => {
      const d = ev.target;
      if (d && d.dataset && d.dataset.dsec) _dsecOpen.set(d.dataset.dsec, d.open);
    }, true);
    $('.tc-queue-tbody').addEventListener('change', async ev => {
      const sel = ev.target.closest('.tc-prio-sel');
      if (!sel) return;
      const r = await api('/priority', { id: parseInt(sel.dataset.id), priority: sel.value });
      const d = await r.json();
      if (!d.ok) toast(d.error || T('plugin.transcoder.error', 'Erreur'), 'error');
      loadJobs();
    });

    async function loadDetail(id) {
      try {
        const r = await api('/job?id=' + id);
        if (r.status === 404) { _open.delete(id); return; }
        const d = await r.json();
        _details[id] = d;
        const cell = el.querySelector(`.tc-detail-row[data-for="${id}"] .tc-detail`);
        if (cell) {
          const keep = cell.querySelector('details[open]') ? Array.from(cell.querySelectorAll('details')).map(x => x.open) : null;
          cell.innerHTML = renderDetail(d);
          if (keep) cell.querySelectorAll('details').forEach((x, i) => { x.open = !!keep[i]; });
        }
      } catch (e) { console.error('transcoder /job', e); }
    }

    const fmtTime = s => s ? new Date(s).toLocaleString() : '—';
    function kv(rows) {
      return '<div class="tc-kv">' + rows.filter(r => r && r[1] !== undefined && r[1] !== null && r[1] !== '')
        .map(([k, v, raw]) => `<span class="tc-kv-k">${esc(k)}</span><span class="tc-kv-v">${raw ? v : esc(v)}</span>`).join('') + '</div>';
    }
    function section(title, body) {
      return body ? `<div class="tc-dsec"><div class="tc-dsec-hd">${esc(title)}</div>${body}</div>` : '';
    }

    function renderDetail(j) {
      const i = j.info || {}, p = j.params || {}, lv = j.live || {};
      const pr = presetById(p.preset || p.audio_preset);
      const LAYOUT = { auto: T('plugin.transcoder.layout_auto', 'Selon le preset'), tracks: T('plugin.transcoder.layout_tracks', 'Pistes telles quelles'),
        mono: T('plugin.transcoder.layout_mono', 'Une piste mono par canal'), stereo: T('plugin.transcoder.layout_stereo', 'Programme stéréo (2 premiers canaux)'),
        poly: T('plugin.transcoder.layout_poly', 'Une piste polyphonique'), none: T('plugin.transcoder.layout_none', 'Sans audio') };
      const out = [];

      out.push(section(T('plugin.transcoder.d_files', 'Fichiers'), kv([
        [T('plugin.transcoder.source', 'Source'), j.input],
        [T('plugin.transcoder.output', 'Sortie'), '/mnt/media/' + j.output],
        [T('plugin.transcoder.d_size', 'Taille produite'), i.result ? fmtSize(i.result.size) : (lv.size ? fmtSize(lv.size) + ' ' + T('plugin.transcoder.d_so_far', '(en cours)') : '')],
      ])));

      out.push(section(T('plugin.transcoder.d_request', 'Demande'), kv([
        [T('plugin.transcoder.mode', 'Mode'), MODE_LABELS[j.type] || j.type],
        [T('plugin.transcoder.codec', 'Codec'), pr ? pr.label : ''],
        [T('plugin.transcoder.resolution', 'Résolution'), p.width && p.height ? p.width + '×' + p.height : ''],
        [T('plugin.transcoder.cadence', 'Cadence'), p.cadence || (p.fps ? p.fps + ' i/s' : '')],
        [T('plugin.transcoder.src_scan', 'Balayage source'), p.src_scan && p.src_scan !== 'auto' ? p.src_scan.toUpperCase() : ''],
        [T('plugin.transcoder.audio_layout', 'Disposition'), p.audio ? LAYOUT[p.audio] || p.audio : ''],
        [T('plugin.transcoder.loudness', 'Normaliser EBU R128 (−23 LUFS)'), p.loudness ? '✓' : ''],
        [T('plugin.transcoder.range', 'Plage'), p.in_point || p.out_point ? (p.in_point || '0') + ' → ' + (p.out_point || 'fin') : ''],
        [T('plugin.transcoder.priority', 'Priorité'), PRIO_LABEL[j.priority || 0]],
        [T('plugin.transcoder.d_origin', 'Origine'), p._farm_job ? T('plugin.transcoder.d_farm', 'ferme de transcodage (job n° {n})').replace('{n}', p._farm_job)
          : p._wf_delete_input !== undefined ? T('plugin.transcoder.d_wf', 'watchfolder') : ''],
      ])));

      const plan = [];
      if (i.video) plan.push([T('plugin.transcoder.video', 'Vidéo'), i.video]);
      if (i.audio) plan.push([T('plugin.transcoder.audio', 'Audio'), i.audio]);
      if (i.loudness) {
        const l = i.loudness;
        plan.push(['EBU R128', `${l.measured_lufs} LUFS · ${T('plugin.transcoder.d_peak', 'crête')} ${l.true_peak_dbtp} dBTP → ${l.gain_db > 0 ? '+' : ''}${l.gain_db} dB`]);
      }
      let planHtml = plan.length ? kv(plan) : '';
      if ((i.notes || []).length) planHtml += '<ul class="tc-notes">' + i.notes.map(n => `<li>⚠ ${esc(n)}</li>`).join('') + '</ul>';
      out.push(section(T('plugin.transcoder.d_plan', 'Ce que fait le job'), planHtml
        || (j.status === 'pending' ? `<span class="tc-muted">${esc(T('plugin.transcoder.d_plan_later', 'Établi au démarrage, après analyse de la source.'))}</span>` : '')));

      if (i.source && (i.source.video || (i.source.audio || []).length)) {
        out.push(section(T('plugin.transcoder.d_source', 'Source analysée'), renderProbe(Object.assign({ container: '', size: 0 }, i.source))));
      }

      const run = [
        [T('plugin.transcoder.d_created', 'Créé'), fmtTime(j.created_at)],
        [T('plugin.transcoder.d_started', 'Démarré'), j.started_at ? fmtTime(j.started_at) : (j.queue_pos ? T('plugin.transcoder.queue_pos', 'n° {n} dans la file').replace('{n}', j.queue_pos) : '')],
        [T('plugin.transcoder.d_wait', 'Attente en file'), j.started_at ? fmtDur((new Date(j.started_at) - new Date(j.created_at)) / 1000) : ''],
        [T('plugin.transcoder.d_finished', 'Terminé'), j.completed_at ? fmtTime(j.completed_at) : ''],
        [T('plugin.transcoder.duration', 'Durée'), runDuration(j)],
      ];
      if (j.status === 'running') {
        run.push([T('plugin.transcoder.progress', 'Progression'), Math.round((j.progress || 0) * 100) + ' %'
          + (lv.out_time_s != null && lv.total_s ? ` (${fmtDur(lv.out_time_s)} / ${fmtDur(lv.total_s)})` : '')]);
        run.push([T('plugin.transcoder.eta', 'reste'), lv.eta_s != null ? fmtDur(lv.eta_s) : '']);
        run.push([T('plugin.transcoder.d_speed', 'Vitesse'), lv.speed ? '×' + lv.speed.toFixed(2) + ' ' + T('plugin.transcoder.d_realtime', 'le temps réel') : '']);
        run.push(['fps', lv.fps ? String(Math.round(lv.fps * 10) / 10) : '']);
        run.push([T('plugin.transcoder.d_frame', 'Image'), lv.frame || '']);
        run.push([T('plugin.transcoder.d_bitrate', 'Débit'), lv.bitrate && lv.bitrate !== 'N/A' ? lv.bitrate : '']);
      }
      if (i.result) {
        run.push([T('plugin.transcoder.d_encode', 'Encodage'), fmtDur(i.result.encode_s)
          + (i.result.realtime_factor ? ' · ×' + i.result.realtime_factor + ' ' + T('plugin.transcoder.d_realtime', 'le temps réel') : '')]);
      }
      if (i.threads) run.push([T('plugin.transcoder.d_threads', 'Threads'),
        T('plugin.transcoder.d_threads_v', '{t} ({c} cœurs ÷ {n} simultanés)')
          .replace('{t}', i.threads.per_job).replace('{c}', i.threads.usable_cpus).replace('{n}', i.threads.max_concurrent)]);
      out.push(section(T('plugin.transcoder.d_run', 'Exécution'), kv(run)));

      if (j.error) out.push(section(T('plugin.transcoder.d_error', 'Erreur'), `<pre class="tc-pre tc-err">${esc(j.error)}</pre>`));
      const tail = j.log_tail || i.log_tail;
      if (tail && tail.length) {
        out.push(`<details class="tc-dsec" data-dsec="${j.id}:log"${dsecOpen(j.id, 'log', j.status === 'failed') ? ' open' : ''}><summary class="tc-dsec-hd">${esc(T('plugin.transcoder.d_log', 'Journal ffmpeg'))}</summary><pre class="tc-pre">${esc(tail.join('\n'))}</pre></details>`);
      }
      if (i.cmd) {
        const c = i.cmd.map(a => /[\s'"|;&()\[\]]/.test(a) ? "'" + a.replace(/'/g, "'\\''") + "'" : a).join(' ');
        out.push(`<details class="tc-dsec" data-dsec="${j.id}:cmd"${dsecOpen(j.id, 'cmd', false) ? ' open' : ''}><summary class="tc-dsec-hd">${esc(T('plugin.transcoder.d_cmd', 'Commande ffmpeg'))}</summary><pre class="tc-pre">${esc(c)}</pre><button class="btn tc-mini" data-action="copy" data-text="${esc(c)}">${esc(T('plugin.transcoder.copy', 'Copier'))}</button></details>`);
      }
      return out.join('');
    }

    // ── Barre d'outils de la file ─────────────────────────────────────────
    let _searchTimer = null;
    $('.tc-q-search').addEventListener('input', ev => {
      clearTimeout(_searchTimer);
      _searchTimer = setTimeout(() => { Q.q = ev.target.value.trim(); loadJobs(); }, 250);
    });
    $$('.tc-q-chip').forEach(b => b.onclick = () => {
      Q.status = b.dataset.status;
      $$('.tc-q-chip').forEach(x => x.classList.toggle('active', x === b));
      loadJobs();
    });
    $('.tc-q-type').onchange = ev => { Q.type = ev.target.value; loadJobs(); };
    $('.tc-q-conc-input').addEventListener('change', async ev => {
      const n = parseInt(ev.target.value);
      const r = await api('/concurrency', { max_concurrent: n });
      const d = await r.json();
      if (d.ok) toast(T('plugin.transcoder.conc_set', 'Jobs simultanés : {n}').replace('{n}', d.max_concurrent), 'info');
      else { toast(d.error || T('plugin.transcoder.error', 'Erreur'), 'error'); ev.target.value = _limit; }
      loadJobs();
    });
    $('.tc-q-purge').onclick = async () => {
      if (!confirm(T('plugin.transcoder.purge_confirm', 'Retirer de la liste les jobs terminés et annulés ? Les fichiers produits ne sont pas supprimés.'))) return;
      const r = await api('/purge', { status: ['done', 'cancelled'] });
      const d = await r.json();
      if (d.ok) toast(T('plugin.transcoder.purged', '{n} job(s) retiré(s)').replace('{n}', d.deleted), 'info');
      loadJobs();
    };

    // ── Formulaire de métadonnées (base des médias) ───────────────────────
    // Propose les champs DÉFINIS dans la base (titre / description / mots-clés + champs
    // personnalisés, /api/media/fields), chacun avec le contrôle de son type ; toute autre clé
    // se pose par une ligne libre. Sert au réglage du transcodeur ET à chaque dossier de dépôt.
    let _metaDefs = null;
    async function metaDefs() {
      if (_metaDefs) return _metaDefs;
      const base = [
        { key: 'title', label: T('plugin.transcoder.meta_title', 'Titre'), type: 'text' },
        { key: 'description', label: T('plugin.transcoder.meta_desc', 'Description'), type: 'longtext' },
        { key: 'keywords', label: T('plugin.transcoder.meta_kw', 'Mots-clés'), type: 'text' },
      ];
      let custom = [];
      try {
        const r = await fetch('/api/media/fields');
        if (r.ok) custom = (await r.json()).fields || [];
      } catch (e) { /* base des médias injoignable : les champs de base et les lignes libres restent */ }
      _metaDefs = base.concat(custom);
      return _metaDefs;
    }
    function metaControl(def, value) {
      const opt = o => (o && typeof o === 'object') ? { v: o.value, l: o.label || o.value } : { v: o, l: o };
      let c;
      if (def.type === 'longtext') { c = document.createElement('textarea'); c.rows = 2; c.value = value; }
      else if (def.type === 'enum') {
        c = document.createElement('select');
        c.appendChild(new Option('—', ''));
        (def.options || []).map(opt).forEach(o => c.appendChild(new Option(o.l, o.v)));
        if (value && ![...c.options].some(o => o.value === value)) c.appendChild(new Option(value, value));
        c.value = value;
      } else if (def.type === 'bool') {
        c = document.createElement('select');
        c.appendChild(new Option('—', ''));
        c.appendChild(new Option(T('plugin.transcoder.yes', 'Oui'), 'true'));
        c.appendChild(new Option(T('plugin.transcoder.no', 'Non'), 'false'));
        c.value = ['oui', '1'].includes(value) ? 'true' : (value === 'non' || value === '0' ? 'false' : value);
      } else {
        c = document.createElement('input');
        c.type = def.type === 'number' ? 'number' : (def.type === 'date' ? 'date' : 'text');
        if (def.type === 'number') c.step = 'any';
        c.value = value;
      }
      c.className = 'tc-meta-ctl';
      return c;
    }
    // host : conteneur vide. → { set(dict), get() → dict } (get ignore les valeurs vides)
    function metaForm(host) {
      host.classList.add('tc-meta-form');
      let values = {};
      const rows = [];   // { key, ctl } pour les champs définis
      let defs = [];
      function addFree(k, v) {
        const row = document.createElement('div'); row.className = 'tc-meta-free';
        const ik = document.createElement('input'); ik.type = 'text'; ik.className = 'tc-meta-fk'; ik.value = k || '';
        ik.placeholder = T('plugin.transcoder.meta_key', 'clé');
        const iv = document.createElement('input'); iv.type = 'text'; iv.className = 'tc-meta-fv'; iv.value = v || '';
        iv.placeholder = T('plugin.transcoder.meta_val', 'valeur');
        const x = document.createElement('button'); x.type = 'button'; x.className = 'tc-wf-del'; x.textContent = '×';
        x.onclick = () => row.remove();
        row.append(ik, iv, x);
        host.querySelector('.tc-meta-frees').appendChild(row);
      }
      async function render() {
        defs = await metaDefs();
        host.innerHTML = '';
        rows.length = 0;
        const known = new Set(defs.map(d => d.key));
        defs.forEach(d => {
          const lab = document.createElement('label'); lab.className = 'tc-meta-row';
          const sp = document.createElement('span'); sp.className = 'tc-field-label'; sp.textContent = d.label || d.key;
          sp.title = d.key;
          const ctl = metaControl(d, values[d.key] != null ? String(values[d.key]) : '');
          lab.append(sp, ctl); host.appendChild(lab);
          rows.push({ key: d.key, ctl });
        });
        const fr = document.createElement('div'); fr.className = 'tc-meta-frees'; host.appendChild(fr);
        Object.keys(values).filter(k => !known.has(k)).forEach(k => addFree(k, String(values[k])));
        const add = document.createElement('button'); add.type = 'button'; add.className = 'btn tc-meta-add';
        add.textContent = '+ ' + T('plugin.transcoder.meta_free', 'Ligne libre');
        add.onclick = () => addFree('', '');
        host.appendChild(add);
      }
      const ready = render();
      return {
        ready,
        async set(d) { values = Object.assign({}, d || {}); await render(); },
        get() {
          const out = {};
          rows.forEach(r => { const v = String(r.ctl.value || '').trim(); if (v) out[r.key] = v; });
          host.querySelectorAll('.tc-meta-free').forEach(f => {
            const k = f.querySelector('.tc-meta-fk').value.trim(), v = f.querySelector('.tc-meta-fv').value.trim();
            if (k && v) out[k] = v;
          });
          return out;
        },
      };
    }

    // Onglet « Métadonnées » : réglage du transcodeur, appliqué à toutes les sorties.
    const outMeta = metaForm($('.tc-outmeta-form'));
    (async () => {
      try {
        const d = await (await api('/meta')).json();
        await outMeta.set(d.meta || {});
      } catch (e) { $('.tc-outmeta-info').textContent = T('plugin.transcoder.error', 'Erreur') + ' : ' + e; }
    })();
    $('.tc-outmeta-save').onclick = async () => {
      const r = await api('/meta', { meta: outMeta.get() });
      const d = await r.json();
      if (d.ok) toast(T('plugin.transcoder.meta_saved', 'Métadonnées des sorties enregistrées'), 'info');
      else toast(d.error || T('plugin.transcoder.error', 'Erreur'), 'error');
    };

    // ── Watchfolders ──────────────────────────────────────────────────────
    function fillWfPresets() {
      const op = $('.tc-wf-op').value;
      const sel = $('.tc-wf-preset');
      if (op === 'video') fillVideoPresets(sel);
      else if (op === 'slate') { sel.innerHTML = ''; sel.appendChild(new Option('H.264 (mire)', '')); }
      else fillAudioPresets(sel);
      $('.tc-wf-cadence').closest('.tc-field').style.display = op === 'video' ? '' : 'none';
    }
    $('.tc-wf-op').addEventListener('change', fillWfPresets);

    async function loadWatchfolders() {
      try {
        const r = await api('/watchfolders');
        const d = await r.json();
        if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
        renderWatchfolders(d.watchfolders || []);
      } catch(e) {
        console.error('transcoder /watchfolders', e);
        showLoadError('.tc-wf-list', e);
      }
    }

    function renderWatchfolders(wfs) {
      const list = $('.tc-wf-list');
      if (!wfs.length) {
        list.innerHTML = '<div class="tc-browser-msg">' + esc(T('plugin.transcoder.no_wf','Aucun watchfolder configuré')) + '</div>';
        return;
      }
      list.innerHTML = wfs.map(w => {
        const p = w.params || {};
        const pr = presetById(p.preset || p.audio_preset);
        const extra = [pr ? pr.label : '', p.cadence || '', p.loudness ? 'R128' : ''].filter(Boolean).join(' · ');
        return `<div class="tc-wf-row" data-enabled="${w.enabled ? 'true' : 'false'}" data-id="${w.id}">
          <div class="tc-wf-info">
            <div class="tc-wf-name-txt">${esc(w.name || w.input_dir)}</div>
            <div class="tc-wf-dirs">${esc(w.input_dir)} → ${esc(w.output_dir)}${extra ? ' · ' + esc(extra) : ''}</div>
          </div>
          <span class="tc-wf-op-badge">${esc(MODE_LABELS[w.operation] || w.operation)}</span>
          <button class="tc-wf-toggle" data-action="toggle" data-id="${w.id}">${esc(w.enabled ? T('plugin.transcoder.wf_on', 'Actif') : T('plugin.transcoder.wf_off', 'Inactif'))}</button>
          <button class="tc-wf-del" data-action="delete" data-id="${w.id}" title="${esc(T('plugin.transcoder.delete','Supprimer'))}">×</button>
        </div>`;
      }).join('');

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

    const wfMeta = metaForm($('.tc-wf-meta'));
    $('.tc-wf-add-btn').onclick = async () => {
      const inDir  = $('.tc-wf-indir').value.trim();
      const outDir = $('.tc-wf-outdir').value.trim();
      if (!inDir || !outDir) { toast(T('plugin.transcoder.wf_dirs_required', 'Dossiers entrant et sortant requis'), 'warning'); return; }
      const op      = $('.tc-wf-op').value;
      const preset  = $('.tc-wf-preset').value;
      const delInp  = $('.tc-wf-delete').checked;
      const name    = $('.tc-wf-name').value.trim() || inDir;
      const params  = op === 'video' ? { preset } : (op === 'slate' ? {} : { audio_preset: preset });
      const cad = $('.tc-wf-cadence').value;
      if (op === 'video' && cad) params.cadence = cad;
      if ($('.tc-wf-loudness').checked) params.loudness = true;
      if ($('.tc-wf-priority').value !== 'normal') params.priority = $('.tc-wf-priority').value;
      // Métadonnées posées sur les sorties de CE dossier (en plus de celles du transcodeur, ⚙).
      const meta = wfMeta.get();
      if (Object.keys(meta).length) params.meta = meta;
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
        $('.tc-wf-loudness').checked = false;
        wfMeta.set({});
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
    browseTo('');
    loadPresets().then(loadWatchfolders);
    loadJobs();
    this._stop = () => { _alive = false; if (_jobsTimer) clearTimeout(_jobsTimer); _jobsTimer = null; };
  },

  unmount() {
    if (this._stop) this._stop();
  }
};
