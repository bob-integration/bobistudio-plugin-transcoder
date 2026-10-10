# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

# ─────────────────────────────────────────────────────────────────────────────
# Transcoder plugin — file-based video/audio conversion using ffmpeg.
# Operations: video transcode, audio transcode, audio extract, slate (audio→video),
# watchfolder (auto-process incoming files).
#
# str.format() TEMPLATE: ONLY placeholders are {{config}}, {{hostname}}, {{plugin_version}}.
# Every other literal brace MUST be doubled {{ }}.
# ─────────────────────────────────────────────────────────────────────────────
import os, json, time, signal, sqlite3, threading, subprocess, datetime
from http.server import HTTPServer, BaseHTTPRequestHandler

CONFIG         = {config}
HOSTNAME       = "{hostname}"
PLUGIN_VERSION = "{plugin_version}"

# ─── Niveau de log ─────────────────────────────────────────────────────────
# `log_level` (config_schema du plugin, défaut « info ») filtre les impressions du script.
# Le critère n'est PAS « verbeux vs silencieux » mais ÉVÉNEMENT vs MÉTRIQUE :
#   debug   — le lance-flammes : par trame, par bande, décisions internes
#   info    — ÉVÉNEMENTS rares et signifiants  ← DÉFAUT (toujours visible) : démarrage/
#             arrêt, session ouverte/fermée, changement de format, reconnexion, repli sur
#             un chemin dégradé, entrée qui apparaît/disparaît, rebascule.
#   warning — anomalies et replis subis
#   error   — échecs
# RÈGLE 1 : après une panne, le journal PAR DÉFAUT doit permettre de RECONSTITUER
#   l'histoire. Élever le niveau après coup ne récupère RIEN : ce qui n'a pas été écrit
#   est perdu. On ne coupe donc pas l'information, on coupe la redondance.
# RÈGLE 2 : une MÉTRIQUE PÉRIODIQUE (fps, compteurs) ne se journalise PAS — elle est déjà
#   publiée sur :8080 et échantillonnée par l'orchestrateur. La journaliser duplique la
#   mesure ET consomme la fenêtre de rétention (journal Docker non roté : le bruit purge
#   les lignes utiles anciennes). Au mieux `debug`.
# RÈGLE 3 : un événement qui peut partir EN RAFALE s'AGRÈGE sur une fenêtre et sort en UNE
#   ligne périodique (« N frames lentes sur la dernière minute, pire … ») — le signal
#   reste, le spam disparaît.
# Réglable à chaud, sans redéployer, quand le plugin expose l'endpoint de contrôle :
# POST :8082/log_level {{"level": "debug"}} (exposé aux macros via param_tree/actions).
_LOG_ORDER = {{"debug": 10, "info": 20, "warning": 30, "error": 40}}
LOG_LEVEL = str(CONFIG.get("log_level") or "info").strip().lower()
if LOG_LEVEL not in _LOG_ORDER:
    LOG_LEVEL = "info"
_LOG_MIN = _LOG_ORDER[LOG_LEVEL]


def log(msg, niveau="info"):
    """Impression gatée par le niveau de log courant (défaut du message : « info »)."""
    if _LOG_ORDER.get(niveau, 20) >= _LOG_MIN:
        print(msg, flush=True)


def set_log_level(niveau):
    """Change le niveau à chaud. Renvoie True si le niveau est reconnu."""
    global LOG_LEVEL, _LOG_MIN
    lv = str(niveau or "").strip().lower()
    if lv not in _LOG_ORDER:
        return False
    LOG_LEVEL, _LOG_MIN = lv, _LOG_ORDER[lv]
    return True



MEDIA_ROOT  = str(CONFIG.get("media_root") or "/mnt/media")
MAX_WORKERS = max(1, min(4, int(CONFIG.get("max_concurrent") or 1)))
DB_PATH     = os.path.join(MEDIA_ROOT, ".transcoder.db")

# ─── Presets ──────────────────────────────────────────────────────────────────
VIDEO_PRESETS = {{
    "h264_proxy":    {{"codec": "libx264",   "preset": "veryfast", "crf": "28",  "pix_fmt": "yuv420p", "ext": ".mp4"}},
    "h264_standard": {{"codec": "libx264",   "preset": "medium",   "crf": "23",  "pix_fmt": "yuv420p", "ext": ".mp4"}},
    "h264_hq":       {{"codec": "libx264",   "preset": "slow",     "crf": "18",  "pix_fmt": "yuv420p", "ext": ".mp4"}},
    "h265_standard": {{"codec": "libx265",   "preset": "medium",   "crf": "28",  "pix_fmt": "yuv420p", "ext": ".mp4"}},
    "prores_hq":     {{"codec": "prores_ks", "extra": ["-profile:v", "3", "-vendor", "ap10"], "pix_fmt": "yuv422p10le", "ext": ".mov"}},
    "ffv1":          {{"codec": "ffv1",       "pix_fmt": "yuv422p", "ext": ".mkv"}},
    "dnxhd_sq":      {{"codec": "dnxhd",     "bitrate": "115M",    "pix_fmt": "yuv422p", "ext": ".mov"}},
    "dnxhd_hq":      {{"codec": "dnxhd",     "bitrate": "175M",    "pix_fmt": "yuv422p", "ext": ".mov"}},
    "dnxhd_hqx":     {{"codec": "dnxhd",     "bitrate": "220M",    "pix_fmt": "yuv422p", "ext": ".mov"}},
    "avcintra_50":   {{"codec": "libx264",   "bitrate": "50M",     "pix_fmt": "yuv422p",
                       "extra": ["-bf", "0", "-g", "1", "-profile:v", "high422"], "ext": ".mxf"}},
    "avcintra_100":  {{"codec": "libx264",   "bitrate": "100M",    "pix_fmt": "yuv422p",
                       "extra": ["-bf", "0", "-g", "1", "-profile:v", "high422"], "ext": ".mxf"}},
}}

AUDIO_PRESETS = {{
    "aac_192":  {{"codec": "aac",        "bitrate": "192k", "ext": ".m4a"}},
    "aac_256":  {{"codec": "aac",        "bitrate": "256k", "ext": ".m4a"}},
    "mp3_320":  {{"codec": "libmp3lame", "bitrate": "320k", "ext": ".mp3"}},
    "wav_pcm":  {{"codec": "pcm_s24le",  "ext": ".wav"}},
    "flac":     {{"codec": "flac",       "ext": ".flac"}},
    "opus_128": {{"codec": "libopus",    "bitrate": "128k", "ext": ".ogg"}},
}}

MEDIA_EXTS = (".mp4", ".mkv", ".mov", ".mxf", ".avi", ".ts", ".m2ts",
              ".mp3", ".wav", ".aac", ".flac", ".ogg", ".m4a", ".opus")
VIDEO_EXTS  = (".mp4", ".mkv", ".mov", ".mxf", ".avi", ".ts", ".m2ts")

bus_error = threading.Event()
def _handle_sigbus(signum, frame): bus_error.set()
signal.signal(signal.SIGBUS, _handle_sigbus)


# ─── DB ───────────────────────────────────────────────────────────────────────
_db_lock = threading.Lock()

def _db():
    os.makedirs(MEDIA_ROOT, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        type         TEXT NOT NULL,
        input        TEXT NOT NULL,
        output       TEXT NOT NULL,
        params       TEXT,
        status       TEXT NOT NULL DEFAULT 'pending',
        progress     REAL NOT NULL DEFAULT 0,
        error        TEXT,
        created_at   TEXT,
        completed_at TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS watchfolders (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        name         TEXT,
        input_dir    TEXT NOT NULL,
        output_dir   TEXT NOT NULL,
        operation    TEXT NOT NULL,
        params       TEXT,
        delete_input INTEGER NOT NULL DEFAULT 0,
        enabled      INTEGER NOT NULL DEFAULT 1,
        last_scan    TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS settings (
        key   TEXT PRIMARY KEY,
        value TEXT
    )""")
    conn.commit()
    return conn

def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")

def _get_setting(key, default=None):
    try:
        with _db_lock:
            conn = _db()
            r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            conn.close()
        return json.loads(r["value"]) if r else default
    except Exception:
        return default

def _set_setting(key, value):
    with _db_lock:
        conn = _db()
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))
        conn.commit()
        conn.close()


# ─── Sécurité chemin ──────────────────────────────────────────────────────────
EXT_ROOT = "/mnt/ext"   # dossiers réseau accordés au projet (service storage), lecture seule


def _safe(rel, allow_ext=False):
    """Résout rel sous MEDIA_ROOT ; lève ValueError si path-traversal. `allow_ext` : une ENTRÉE
    peut aussi être un chemin absolu sous /mnt/ext (dossier réseau) — jamais une sortie, le
    montage est en lecture seule."""
    rel = rel or ""
    if allow_ext and (rel == EXT_ROOT or rel.startswith(EXT_ROOT + "/")):
        root = os.path.realpath(EXT_ROOT)
        target = os.path.realpath(rel)
    else:
        root = os.path.realpath(MEDIA_ROOT)
        target = os.path.realpath(os.path.join(MEDIA_ROOT, rel.lstrip("/")))
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("path traversal refusé")
    return target


# ─── ffprobe durée ────────────────────────────────────────────────────────────
def _probe_duration(path):
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            stderr=subprocess.DEVNULL, timeout=15)
        return float(out.strip())
    except Exception:
        return None


# ─── Construction commandes ffmpeg ────────────────────────────────────────────
def _res_args(params):
    """Retourne les args ffmpeg pour résolution/fps si demandés."""
    args = []
    w = params.get("width") or 0
    h = params.get("height") or 0
    if w and h:
        args += ["-vf", "scale=%d:%d" % (int(w), int(h))]
    fps = params.get("fps")
    if fps:
        args += ["-r", str(fps)]
    return args

def _build_video_cmd(inp, out, params):
    preset_key = params.get("preset") or "h264_standard"
    p = VIDEO_PRESETS.get(preset_key) or VIDEO_PRESETS["h264_standard"]
    cmd = ["ffmpeg", "-hide_banner", "-y",
           "-progress", "pipe:1", "-nostats",
           "-i", inp]
    cmd += _res_args(params)
    cmd += ["-c:v", p["codec"]]
    if p.get("preset"):   cmd += ["-preset", p["preset"]]
    if p.get("crf"):      cmd += ["-crf", p["crf"]]
    if p.get("bitrate"):  cmd += ["-b:v", p["bitrate"]]
    if p.get("pix_fmt"):  cmd += ["-pix_fmt", p["pix_fmt"]]
    if p.get("extra"):    cmd += p["extra"]
    cmd += ["-c:a", "aac", "-b:a", "192k", out]
    return cmd

def _build_audio_cmd(inp, out, params):
    preset_key = params.get("audio_preset") or "aac_192"
    p = AUDIO_PRESETS.get(preset_key) or AUDIO_PRESETS["aac_192"]
    cmd = ["ffmpeg", "-hide_banner", "-y",
           "-progress", "pipe:1", "-nostats",
           "-i", inp, "-vn", "-c:a", p["codec"]]
    if p.get("bitrate"): cmd += ["-b:a", p["bitrate"]]
    cmd.append(out)
    return cmd

def _build_extract_cmd(inp, out, params):
    preset_key = params.get("audio_preset") or "wav_pcm"
    p = AUDIO_PRESETS.get(preset_key) or AUDIO_PRESETS["wav_pcm"]
    cmd = ["ffmpeg", "-hide_banner", "-y",
           "-progress", "pipe:1", "-nostats",
           "-i", inp, "-vn", "-c:a", p["codec"]]
    if p.get("bitrate"): cmd += ["-b:a", p["bitrate"]]
    cmd.append(out)
    return cmd

def _build_slate_cmd(inp, out, params):
    w     = int(params.get("width") or 1920)
    h     = int(params.get("height") or 1080)
    fps   = params.get("fps") or 25
    bg    = params.get("bg_color") or "black"
    fg    = params.get("fg_color") or "white"
    text  = (params.get("text") or "").replace("'", "\\'").replace(":", "\\:")
    size  = int(params.get("font_size") or 72)
    drawtext = ("drawtext=text='%s':fontcolor=%s:fontsize=%d"
                ":x=(w-text_w)/2:y=(h-text_h)/2" % (text, fg, size))
    cmd = ["ffmpeg", "-hide_banner", "-y",
           "-progress", "pipe:1", "-nostats",
           "-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=%s" % (bg, w, h, fps),
           "-i", inp,
           "-filter_complex", "[0:v]%s[v]" % drawtext,
           "-map", "[v]", "-map", "1:a",
           "-c:v", "libx264", "-preset", "medium", "-crf", "23",
           "-c:a", "aac", "-b:a", "192k",
           "-shortest", out]
    return cmd

def _build_cmd(job_type, inp, out, params):
    if job_type == "video":   return _build_video_cmd(inp, out, params)
    if job_type == "audio":   return _build_audio_cmd(inp, out, params)
    if job_type == "extract": return _build_extract_cmd(inp, out, params)
    if job_type == "slate":   return _build_slate_cmd(inp, out, params)
    raise ValueError("type inconnu: %s" % job_type)

def _output_ext(job_type, params):
    if job_type in ("video",):
        p = VIDEO_PRESETS.get(params.get("preset") or "h264_standard") or {{}}
        return p.get("ext", ".mp4")
    if job_type in ("audio", "extract"):
        p = AUDIO_PRESETS.get(params.get("audio_preset") or "wav_pcm") or {{}}
        return p.get("ext", ".wav")
    if job_type == "slate":
        return ".mp4"
    return ".mp4"


# ─── Job worker ───────────────────────────────────────────────────────────────
_running_procs = {{}}   # {{job_id: proc}}
_procs_lock    = threading.Lock()

def _job_worker():
    while True:
        time.sleep(1)
        # Prendre le prochain job pending
        with _db_lock:
            conn = _db()
            row = conn.execute(
                "SELECT * FROM jobs WHERE status='pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                conn.close(); continue
            job = dict(row)
            conn.execute("UPDATE jobs SET status='running', progress=0 WHERE id=?", (job["id"],))
            conn.commit(); conn.close()

        job_id  = job["id"]
        try:
            params  = json.loads(job["params"] or "{{}}")
        except Exception:
            params  = {{}}
        inp     = _safe(job["input"], allow_ext=True)
        out     = _safe(job["output"])

        # Créer le dossier de sortie si besoin
        try:
            os.makedirs(os.path.dirname(out), exist_ok=True)
        except Exception:
            pass

        # Durée totale pour calcul de progression
        total_s = _probe_duration(inp) or 0.0

        try:
            cmd = _build_cmd(job["type"], inp, out, params)
        except Exception as e:
            with _db_lock:
                conn = _db()
                conn.execute("UPDATE jobs SET status='failed', error=?, completed_at=? WHERE id=?",
                             (str(e), _now(), job_id))
                conn.commit(); conn.close()
            continue

        # Lancer ffmpeg
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True
            )
        except Exception as e:
            with _db_lock:
                conn = _db()
                conn.execute("UPDATE jobs SET status='failed', error=?, completed_at=? WHERE id=?",
                             (str(e), _now(), job_id))
                conn.commit(); conn.close()
            continue

        with _procs_lock:
            _running_procs[job_id] = proc

        # Lire la progression depuis stdout (-progress pipe:1)
        last_db_update = time.time()
        progress = 0.0
        stderr_lines = []

        def _read_stderr():
            for ln in proc.stderr:
                stderr_lines.append(ln.rstrip())
                del stderr_lines[:-30]

        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_err.start()

        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    ms = int(line.split("=")[1])
                    if total_s > 0:
                        progress = min(1.0, (ms / 1000000.0) / total_s)
                except Exception:
                    pass
            # Vérifier annulation
            with _db_lock:
                conn = _db()
                r = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
                conn.close()
            if r and r["status"] == "cancelled":
                proc.terminate()
                try: proc.wait(timeout=5)
                except Exception: proc.kill()
                break
            # Mise à jour DB toutes les 500ms
            if time.time() - last_db_update > 0.5:
                with _db_lock:
                    conn = _db()
                    conn.execute("UPDATE jobs SET progress=? WHERE id=?", (progress, job_id))
                    conn.commit(); conn.close()
                last_db_update = time.time()

        proc.wait()
        t_err.join(timeout=2)

        with _procs_lock:
            _running_procs.pop(job_id, None)

        # Résultat final
        with _db_lock:
            conn = _db()
            # Re-lire le statut (peut avoir été mis à cancelled)
            r = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            current = r["status"] if r else "failed"
            if current not in ("cancelled",):
                if proc.returncode == 0:
                    conn.execute("UPDATE jobs SET status='done', progress=1, completed_at=? WHERE id=?",
                                 (_now(), job_id))
                else:
                    err_msg = "\n".join(stderr_lines[-10:]) or "ffmpeg rc=%d" % proc.returncode
                    conn.execute("UPDATE jobs SET status='failed', error=?, completed_at=? WHERE id=?",
                                 (err_msg, _now(), job_id))
            conn.commit(); conn.close()


# ─── Watchfolder scanner ──────────────────────────────────────────────────────
def _wf_seen_path(wf_id):
    return os.path.join(MEDIA_ROOT, ".wf_seen_%d.json" % wf_id)

def _wf_load_seen(wf_id):
    try:
        with open(_wf_seen_path(wf_id)) as f:
            return set(json.load(f))
    except Exception:
        return set()

def _wf_save_seen(wf_id, seen):
    try:
        with open(_wf_seen_path(wf_id), "w") as f:
            json.dump(list(seen), f)
    except Exception:
        pass

def _wf_scanner():
    # Taille des fichiers au scan précédent (pour stabilité)
    _prev_sizes = {{}}
    while True:
        time.sleep(10)
        try:
            with _db_lock:
                conn = _db()
                wfs = [dict(r) for r in
                       conn.execute("SELECT * FROM watchfolders WHERE enabled=1").fetchall()]
                conn.close()
        except Exception:
            continue

        for wf in wfs:
            wf_id     = wf["id"]
            input_dir = _safe(wf["input_dir"])
            out_dir   = wf["output_dir"]
            op        = wf["operation"]
            try:
                params = json.loads(wf["params"] or "{{}}")
            except Exception:
                params = {{}}
            delete_inp = bool(wf["delete_input"])
            seen = _wf_load_seen(wf_id)

            try:
                files = [f for f in os.listdir(input_dir)
                         if os.path.isfile(os.path.join(input_dir, f))
                         and f.lower().endswith(MEDIA_EXTS)
                         and not f.startswith(".")]
            except Exception:
                continue

            for fn in files:
                fp = os.path.join(input_dir, fn)
                key = "%d:%s" % (wf_id, fn)
                if fn in seen:
                    continue
                # Vérifier stabilité (taille identique sur 2 scans consécutifs)
                try:
                    sz = os.path.getsize(fp)
                except Exception:
                    continue
                prev = _prev_sizes.get(key)
                _prev_sizes[key] = sz
                if prev is None or prev != sz:
                    continue  # pas encore stable

                # Fichier stable → créer job
                base, _ = os.path.splitext(fn)
                ext = _output_ext(op, params)
                out_rel = os.path.join(out_dir, base + ext)
                in_rel  = os.path.join(wf["input_dir"], fn)
                with _db_lock:
                    conn = _db()
                    p = dict(params)
                    if delete_inp:
                        p["_wf_delete_input"] = fp
                    conn.execute(
                        "INSERT INTO jobs(type,input,output,params,created_at) VALUES(?,?,?,?,?)",
                        (op, in_rel, out_rel, json.dumps(p), _now()))
                    conn.commit(); conn.close()
                seen.add(fn)
                _wf_save_seen(wf_id, seen)
                _prev_sizes.pop(key, None)

            # Mettre à jour last_scan
            with _db_lock:
                conn = _db()
                conn.execute("UPDATE watchfolders SET last_scan=? WHERE id=?", (_now(), wf_id))
                conn.commit(); conn.close()


# ─── HTTP servers ─────────────────────────────────────────────────────────────
_state_lock = threading.Lock()
_state = {{"plugin_version": PLUGIN_VERSION, "running": True}}

class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with _db_lock:
            try:
                conn = _db()
                running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
                pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0]
                wf_active = conn.execute("SELECT COUNT(*) FROM watchfolders WHERE enabled=1").fetchone()[0]
                conn.close()
            except Exception:
                running = pending = wf_active = 0
        payload = {{"plugin_version": PLUGIN_VERSION, "running": True,
                   "jobs_running": running, "jobs_pending": pending,
                   "watchfolders_active": wf_active}}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())
    def log_message(self, *a): pass


class ControlHandler(BaseHTTPRequestHandler):
    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {{}}
        try: return json.loads(self.rfile.read(n))
        except Exception: return {{}}

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(self.path)
        path   = parsed.path
        qs     = parse_qs(parsed.query)

        if path == "/state":
            with _db_lock:
                try:
                    conn = _db()
                    running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]
                    pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0]
                    wf_active = conn.execute("SELECT COUNT(*) FROM watchfolders WHERE enabled=1").fetchone()[0]
                    conn.close()
                except Exception:
                    running = pending = wf_active = 0
            self._reply(200, {{"plugin_version": PLUGIN_VERSION, "media_root": MEDIA_ROOT,
                              "jobs_running": running, "jobs_pending": pending,
                              "log_level": LOG_LEVEL,   # lisible en condition de macro
                              "watchfolders_active": wf_active}})

        elif path == "/jobs":
            with _db_lock:
                conn = _db()
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY id DESC LIMIT 50").fetchall()
                conn.close()
            jobs = []
            for r in rows:
                j = dict(r)
                try: j["params"] = json.loads(j["params"] or "{{}}")
                except Exception: j["params"] = {{}}
                jobs.append(j)
            self._reply(200, {{"jobs": jobs}})

        elif path == "/watchfolders":
            with _db_lock:
                conn = _db()
                rows = conn.execute("SELECT * FROM watchfolders ORDER BY id").fetchall()
                conn.close()
            wfs = []
            for r in rows:
                w = dict(r)
                try: w["params"] = json.loads(w["params"] or "{{}}")
                except Exception: w["params"] = {{}}
                wfs.append(w)
            self._reply(200, {{"watchfolders": wfs}})

        elif path == "/browse":
            rel = (qs.get("path") or [""])[0]
            try:
                target = _safe(rel)
                if not os.path.isdir(target):
                    self._reply(400, {{"error": "pas un dossier"}}); return
                items = []
                for name in sorted(os.listdir(target)):
                    full = os.path.join(target, name)
                    try:
                        st = os.stat(full)
                        ext = os.path.splitext(name)[1].lower()
                        items.append({{
                            "name": name,
                            "type": "dir" if os.path.isdir(full) else "file",
                            "size": st.st_size,
                            "mtime": int(st.st_mtime),
                            "ext": ext,
                        }})
                    except OSError:
                        pass
                # Dossiers en premier
                items.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
                self._reply(200, {{"path": rel, "items": items}})
            except ValueError as e:
                self._reply(403, {{"error": str(e)}})
            except Exception as e:
                self._reply(500, {{"error": str(e)}})

        elif path == "/project_format":
            fmt = _get_setting("project_format") or {{}}
            self._reply(200, fmt)

        else:
            self._reply(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read()
        path = self.path

        if path == "/submit":
            job_type = (body.get("type") or "").strip()
            inp      = (body.get("input") or "").strip()
            out      = (body.get("output") or "").strip()
            params   = body.get("params") or {{}}
            if job_type not in ("video", "audio", "extract", "slate"):
                self._reply(400, {{"error": "type invalide"}}); return
            if not inp:
                self._reply(400, {{"error": "input manquant"}}); return
            try:
                _safe(inp, allow_ext=True)
            except ValueError:
                self._reply(403, {{"error": "chemin invalide"}}); return
            # Générer nom de sortie si absent
            if not out:
                base, _ = os.path.splitext(os.path.basename(inp))
                suffix  = "_tc"
                ext     = _output_ext(job_type, params)
                out_dir = params.get("output_dir") or ""
                out     = os.path.join(out_dir, base + suffix + ext)
            with _db_lock:
                conn = _db()
                cur = conn.execute(
                    "INSERT INTO jobs(type,input,output,params,created_at) VALUES(?,?,?,?,?)",
                    (job_type, inp, out, json.dumps(params), _now()))
                job_id = cur.lastrowid
                conn.commit(); conn.close()
            self._reply(200, {{"ok": True, "id": job_id}})

        elif path == "/cancel":
            job_id = body.get("id")
            if not job_id:
                self._reply(400, {{"error": "id manquant"}}); return
            with _db_lock:
                conn = _db()
                r = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
                if r and r["status"] in ("pending", "running"):
                    conn.execute("UPDATE jobs SET status='cancelled', completed_at=? WHERE id=?",
                                 (_now(), job_id))
                    conn.commit()
                conn.close()
            # Tuer le process si running
            with _procs_lock:
                proc = _running_procs.get(job_id)
            if proc:
                try: proc.terminate()
                except Exception: pass
            self._reply(200, {{"ok": True}})

        elif path == "/delete_job":
            job_id = body.get("id")
            if not job_id:
                self._reply(400, {{"error": "id manquant"}}); return
            with _db_lock:
                conn = _db()
                conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
                conn.commit(); conn.close()
            self._reply(200, {{"ok": True}})

        elif path == "/watchfolder/add":
            inp_dir = (body.get("input_dir") or "").strip()
            out_dir = (body.get("output_dir") or "").strip()
            op      = (body.get("operation") or "video").strip()
            if not inp_dir or not out_dir:
                self._reply(400, {{"error": "input_dir et output_dir requis"}}); return
            if op not in ("video", "audio", "extract", "slate"):
                self._reply(400, {{"error": "operation invalide"}}); return
            with _db_lock:
                conn = _db()
                cur = conn.execute(
                    "INSERT INTO watchfolders(name,input_dir,output_dir,operation,params,delete_input,enabled) "
                    "VALUES(?,?,?,?,?,?,1)",
                    (body.get("name") or inp_dir, inp_dir, out_dir, op,
                     json.dumps(body.get("params") or {{}}),
                     1 if body.get("delete_input") else 0))
                wf_id = cur.lastrowid
                conn.commit(); conn.close()
            self._reply(200, {{"ok": True, "id": wf_id}})

        elif path == "/watchfolder/delete":
            wf_id = body.get("id")
            if not wf_id:
                self._reply(400, {{"error": "id manquant"}}); return
            with _db_lock:
                conn = _db()
                conn.execute("DELETE FROM watchfolders WHERE id=?", (wf_id,))
                conn.commit(); conn.close()
            # Supprimer le fichier de tracking
            try: os.remove(_wf_seen_path(wf_id))
            except Exception: pass
            self._reply(200, {{"ok": True}})

        elif path == "/watchfolder/toggle":
            wf_id = body.get("id")
            if not wf_id:
                self._reply(400, {{"error": "id manquant"}}); return
            with _db_lock:
                conn = _db()
                conn.execute("UPDATE watchfolders SET enabled = 1 - enabled WHERE id=?", (wf_id,))
                conn.commit(); conn.close()
            self._reply(200, {{"ok": True}})

        elif path == "/project_format":
            fmt = body or {{}}
            _set_setting("project_format", fmt)
            self._reply(200, {{"ok": True}})

        elif path == "/log_level":
            # Verbosité À CHAUD (pas de redéploiement) : instruction d'incident. Le niveau
            # PERSISTANT reste le champ `log_level` du config_schema ; celui-ci est volatil.
            ok = set_log_level(body.get("level") or body.get("log_level"))
            self._reply(200 if ok else 400, {{"ok": ok, "log_level": LOG_LEVEL}})

        else:
            self._reply(404, {{"error": "not found"}})

    def log_message(self, *a): pass


# ─── Init et démarrage ────────────────────────────────────────────────────────
try:
    os.makedirs(MEDIA_ROOT, exist_ok=True)
    _db().close()
except Exception as e:
    log("DB init error: %s" % e, "error")

# Remettre les jobs "running" au statut "pending" (redémarrage container)
try:
    with _db_lock:
        conn = _db()
        conn.execute("UPDATE jobs SET status='pending', progress=0 WHERE status='running'")
        conn.commit()
        conn.close()
except Exception:
    pass

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8082), ControlHandler).serve_forever(), daemon=True).start()

for _i in range(MAX_WORKERS):
    threading.Thread(target=_job_worker, daemon=True).start()

threading.Thread(target=_wf_scanner, daemon=True).start()

while True:
    time.sleep(5)
