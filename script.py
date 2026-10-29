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
# Every other literal brace MUST be doubled {{{{ }}}}.
# ─────────────────────────────────────────────────────────────────────────────
import os, re, glob, hmac, json, time, shutil, hashlib, sqlite3, tempfile, threading, subprocess, datetime
from fractions import Fraction
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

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
EXT_ROOT    = str(CONFIG.get("ext_root") or "/mnt/ext")   # dossiers réseau du projet, lecture seule


def _parse_meta(v):
    """Métadonnées « clé = valeur », une par ligne (réglage du transcodeur, dossier de dépôt) — ou
    déjà un dict. Clés de base de la base des médias : title, description, keywords ; les autres
    sont ses champs personnalisés (Réglages → Médias)."""
    if isinstance(v, dict):
        return {{str(k).strip(): str(x).strip() for k, x in v.items() if str(k).strip() and str(x).strip()}}
    out = {{}}
    for line in str(v or "").splitlines():
        if "=" in line:
            k, _, x = line.partition("=")
            if k.strip() and x.strip():
                out[k.strip()] = x.strip()
    return out


# Métadonnées posées sur TOUTES les sorties de ce transcodeur. Le formulaire de l'interface les
# PERSISTE dans la base du conteneur (réglage `output_meta`, un dict) et elles s'appliquent à
# chaud ; tant que rien n'a été enregistré, l'ancien réglage texte du déploiement (« clé = valeur »)
# sert d'amorce. Une fois enregistré, même vide, le formulaire fait foi.
LEGACY_OUTPUT_META = _parse_meta(CONFIG.get("output_meta"))
# Jobs simultanés : réglable À CHAUD (/concurrency, UI, macros) et PERSISTÉ dans la base du
# conteneur — la valeur réglée survit au redéploiement. `max_concurrent` du déploiement (< 0.7.0
# il était dans le config_schema) ne sert plus qu'à amorcer une base qui n'a jamais été réglée.
POOL_MAX    = 8
DB_PATH     = os.path.join(MEDIA_ROOT, ".transcoder.db")

# ─── Presets ──────────────────────────────────────────────────────────────────
# Une entrée = ce que le preset GARANTIT, pas seulement des options ffmpeg :
#   audio      "pcm" (24 bits / 48 kHz, le seul audio d'un master) ou "aac" (diffusion web)
#   layout     disposition audio par défaut (cf. _plan_audio) : un master garde ses pistes,
#              un MXF de livraison sépare un canal par piste, un MP4 se réduit à un stéréo
#   interlace  le codec sait coder des trames entrelacées. Faux = une sortie entrelacée est
#              REFUSÉE plutôt que livrée tissée et marquée progressive (DNxHR, H.265 :
#              mesuré le 2026-10-11 avec ffmpeg 7.1, DNxHR + ildct échoue, x265 ignore ildct)
#   sizes      géométries NORMATIVES du format (None = libre). AVC-Intra 50 est anamorphique :
#              1080 → 1440×1080, et c'est le preset qui l'impose, pas l'opérateur.
#
# Les anciens « AVC-Intra » étaient du x264 High 4:2:2 intra avec un débit fixé — pas de
# l'AVC-Intra (la classe x264 n'était pas posée), et ils échouaient TOUJOURS : l'AAC imposé à
# toutes les sorties est refusé par le muxer MXF (relevé 2026-10-11, MXF de 0 octet).
# Débit DNxHD : il ne sert qu'à choisir le profil (CID) ; le débit réel suit la cadence
# (HQ = 185 Mb/s à 25 i/s, 365 à 50). L'encodeur accepte la valeur nominale à toute cadence.
_XDCAM = ["-b:v", "50M", "-minrate", "50M", "-maxrate", "50M", "-bufsize", "17825792",
          "-rc_init_occupancy", "17825792", "-g", "12", "-bf", "2", "-intra_vlc", "1",
          "-non_linear_quant", "1", "-qmin", "1", "-qmax", "12", "-dc", "10",
          "-sc_threshold", "1000000000"]

def _prores(label, prof, pix="yuv422p10le"):
    return {{"label": label, "family": "ProRes", "codec": "prores", "args": ["-profile:v", str(prof)],
            "pix_fmt": pix, "ext": ".mov", "audio": "pcm", "layout": "tracks", "interlace": True}}

def _dnxhr(label, prof, pix="yuv422p"):
    return {{"label": label, "family": "DNxHR", "codec": "dnxhd", "args": ["-profile:v", prof],
            "pix_fmt": pix, "ext": ".mov", "audio": "pcm", "layout": "tracks", "interlace": False}}

VIDEO_PRESETS = {{
    # PROXY DE LECTURE de la base des médias (fiche Infos, lecteur du navigateur) : format FIXE.
    # H.264 High 4:2:0 8 bits, hauteur 540 (jamais agrandie, largeur selon le rapport), cadence
    # d'origine (désentrelacé une image par image), une image clé par seconde (curseur fluide),
    # moov en tête (lecture avant la fin du téléchargement), AAC 128k stéréo = les 2 premiers canaux.
    "playback_proxy": {{"label": "Proxy de lecture (H.264 540p, navigateur)", "family": "H.264 / H.265",
                       "codec": "libx264", "args": ["-profile:v", "high", "-preset", "veryfast", "-crf", "23",
                                                    "-maxrate", "3M", "-bufsize", "6M"],
                       "pix_fmt": "yuv420p", "ext": ".mp4", "audio": "aac", "abitrate": "128k", "layout": "stereo",
                       "interlace": False, "max_h": 540, "gop_s": 1, "faststart": True}},
    "h264_proxy":    {{"label": "H.264 Proxy (crf 28)", "family": "H.264 / H.265", "codec": "libx264",
                      "args": ["-preset", "veryfast", "-crf", "28"], "pix_fmt": "yuv420p", "ext": ".mp4",
                      "audio": "aac", "layout": "stereo", "interlace": True}},
    "h264_standard": {{"label": "H.264 Standard (crf 23)", "family": "H.264 / H.265", "codec": "libx264",
                      "args": ["-preset", "medium", "-crf", "23"], "pix_fmt": "yuv420p", "ext": ".mp4",
                      "audio": "aac", "layout": "stereo", "interlace": True}},
    "h264_hq":       {{"label": "H.264 HQ (crf 18)", "family": "H.264 / H.265", "codec": "libx264",
                      "args": ["-preset", "slow", "-crf", "18"], "pix_fmt": "yuv420p", "ext": ".mp4",
                      "audio": "aac", "layout": "stereo", "interlace": True}},
    "h265_standard": {{"label": "H.265 Standard (crf 28)", "family": "H.264 / H.265", "codec": "libx265",
                      "args": ["-preset", "medium", "-crf", "28", "-tag:v", "hvc1"], "pix_fmt": "yuv420p",
                      "ext": ".mp4", "audio": "aac", "layout": "stereo", "interlace": False}},
    "xdcam_hd422":   {{"label": "XDCAM HD422 50 Mb/s (MXF)", "family": "Livraison MXF", "codec": "mpeg2video",
                      "args": _XDCAM, "pix_fmt": "yuv422p", "ext": ".mxf", "audio": "pcm", "layout": "mono",
                      "interlace": True, "sizes": [(1920, 1080), (1280, 720)]}},
    "avcintra_50":   {{"label": "AVC-Intra 50 (MXF, 1440×1080)", "family": "Livraison MXF", "codec": "libx264",
                      "args": ["-avcintra-class", "50"], "pix_fmt": "yuv420p10le", "ext": ".mxf",
                      "audio": "pcm", "layout": "mono", "interlace": True, "sizes": [(1440, 1080), (960, 720)]}},
    "avcintra_100":  {{"label": "AVC-Intra 100 (MXF)", "family": "Livraison MXF", "codec": "libx264",
                      "args": ["-avcintra-class", "100"], "pix_fmt": "yuv422p10le", "ext": ".mxf",
                      "audio": "pcm", "layout": "mono", "interlace": True, "sizes": [(1920, 1080), (1280, 720)]}},
    "avcintra_200":  {{"label": "AVC-Intra 200 (MXF)", "family": "Livraison MXF", "codec": "libx264",
                      "args": ["-avcintra-class", "200"], "pix_fmt": "yuv422p10le", "ext": ".mxf",
                      "audio": "pcm", "layout": "mono", "interlace": True, "sizes": [(1920, 1080)]}},
    "prores_proxy":  _prores("ProRes 422 Proxy", 0),
    "prores_lt":     _prores("ProRes 422 LT", 1),
    "prores_422":    _prores("ProRes 422", 2),
    "prores_hq":     _prores("ProRes 422 HQ", 3),
    # 4444 : l'alpha de la source est GARDÉ (yuva444p10le, alpha codé 16 bits par l'encodeur). Imposer
    # yuv444p10le le jetait sans rien dire — mesuré le 2026-10-28 sur la Z8 : un QuickTime Animation
    # ARGB transcodé en 4444 sortait sans couche alpha, inutilisable pour un fill + key.
    "prores_4444":   dict(_prores("ProRes 4444", 4, "yuv444p10le"), alpha_pix_fmt="yuva444p10le"),
    "dnxhd_sq":      {{"label": "DNxHD SQ (1080, 8 bits)", "family": "DNxHD / DNxHR", "codec": "dnxhd",
                      "args": ["-b:v", "120M"], "pix_fmt": "yuv422p", "ext": ".mov", "audio": "pcm",
                      "layout": "tracks", "interlace": True, "sizes": [(1920, 1080)]}},
    "dnxhd_hq":      {{"label": "DNxHD HQ (1080, 8 bits)", "family": "DNxHD / DNxHR", "codec": "dnxhd",
                      "args": ["-b:v", "185M"], "pix_fmt": "yuv422p", "ext": ".mov", "audio": "pcm",
                      "layout": "tracks", "interlace": True, "sizes": [(1920, 1080)]}},
    "dnxhd_hqx":     {{"label": "DNxHD HQX (1080, 10 bits)", "family": "DNxHD / DNxHR", "codec": "dnxhd",
                      "args": ["-b:v", "185M"], "pix_fmt": "yuv422p10le", "ext": ".mov", "audio": "pcm",
                      "layout": "tracks", "interlace": True, "sizes": [(1920, 1080)]}},
    "dnxhr_lb":      _dnxhr("DNxHR LB (progressif)", "dnxhr_lb"),
    "dnxhr_sq":      _dnxhr("DNxHR SQ (progressif)", "dnxhr_sq"),
    "dnxhr_hq":      _dnxhr("DNxHR HQ (progressif)", "dnxhr_hq"),
    "dnxhr_hqx":     _dnxhr("DNxHR HQX (progressif, 10 bits)", "dnxhr_hqx", "yuv422p10le"),
    "ffv1":          {{"label": "FFV1 sans perte (archive)", "family": "Archive", "codec": "ffv1",
                      "args": ["-level", "3", "-g", "1", "-slices", "16", "-slicecrc", "1"],
                      "pix_fmt": "yuv422p10le", "ext": ".mkv", "audio": "pcm", "layout": "tracks",
                      "interlace": True}},
}}

AUDIO_PRESETS = {{
    # Proxy de lecture d'un média AUDIO seul (base des médias) : M4A, moov en tête.
    "aac_128":  {{"label": "AAC 128k (proxy de lecture)", "codec": "aac", "bitrate": "128k", "ext": ".m4a", "lossless": False,
                 "faststart": True}},
    "aac_192":  {{"label": "AAC 192k",        "codec": "aac",        "bitrate": "192k", "ext": ".m4a", "lossless": False}},
    "aac_256":  {{"label": "AAC 256k",        "codec": "aac",        "bitrate": "256k", "ext": ".m4a", "lossless": False}},
    "mp3_320":  {{"label": "MP3 320k",        "codec": "libmp3lame", "bitrate": "320k", "ext": ".mp3", "lossless": False}},
    "wav_pcm":  {{"label": "WAV PCM 24 bits", "codec": "pcm_s24le",                     "ext": ".wav", "lossless": True}},
    # FLAC : 8 canaux au plus (format) — mesuré le 2026-10-11, 16 canaux = encodeur non ouvert.
    "flac":     {{"label": "FLAC",            "codec": "flac",                          "ext": ".flac", "lossless": True,
                 "max_channels": 8}},
    "opus_128": {{"label": "Opus 128k",       "codec": "libopus",    "bitrate": "128k", "ext": ".ogg", "lossless": False}},
}}

# CLÉ DE VERSION de la sortie (règle du 2026-10-16) : une sortie n'est pas un nouveau média mais
# une VERSION du média source, nommée par le nom court de son préréglage —
# `clip__a1b2c3_h264.mp4`. Même règle de clé que app/media_naming.valid_version (minuscules et
# chiffres, une lettre d'abord, 16 au plus ; jamais `original`, `proxy`, ni `v1`/`a12`). Un
# préréglage absent d'ici prend son identifiant sans « _ ». `params.version` la remplace.
VERSION_KEYS = {{
    "h264_proxy": "h264proxy", "h264_standard": "h264", "h264_hq": "h264hq", "h265_standard": "h265",
    "xdcam_hd422": "xdcam", "avcintra_50": "avci50", "avcintra_100": "avci100", "avcintra_200": "avci200",
    "prores_proxy": "proresproxy", "prores_lt": "proreslt", "prores_422": "prores", "prores_hq": "proreshq",
    "prores_4444": "prores4444", "dnxhd_sq": "dnxhdsq", "dnxhd_hq": "dnxhdhq", "dnxhd_hqx": "dnxhdhqx",
    "dnxhr_lb": "dnxhrlb", "dnxhr_sq": "dnxhrsq", "dnxhr_hq": "dnxhrhq", "dnxhr_hqx": "dnxhrhqx", "ffv1": "ffv1",
    "aac_192": "aac192", "aac_256": "aac256", "mp3_320": "mp3", "wav_pcm": "wav", "flac": "flac", "opus_128": "opus",
}}
_VERSION_OK = re.compile(r"^[a-z][a-z0-9]{{0,15}}$")
_VERSION_RESERVED = re.compile(r"^(?:original|proxy|[va]\d{{1,3}})$")


def _valid_version(key):
    k = str(key or "")
    return bool(_VERSION_OK.match(k)) and not _VERSION_RESERVED.match(k)


def _version_key(job_type, params):
    """Clé de la version que produit ce job (cf. VERSION_KEYS). PlanError pour une clé imposée invalide."""
    want = str(params.get("version") or "").strip().lower()
    if want:
        if not _valid_version(want):
            raise PlanError("version « %s » invalide : minuscules et chiffres, une lettre d'abord, 16 au plus "
                            "(ni original, ni proxy, ni v1/a1)" % want)
        return want
    if job_type == "video":
        preset = params.get("preset") or "h264_standard"
    elif job_type in ("audio", "extract"):
        preset = params.get("audio_preset") or "wav_pcm"
    else:
        preset = job_type                                  # slate : la version « slate »
    key = (VERSION_KEYS.get(preset) or re.sub(r"[^a-z0-9]", "", str(preset).lower()))[:16]
    return key if _valid_version(key) else ("x" + key)[:16]


def _version_label(job_type, params):
    if job_type == "video":
        return (VIDEO_PRESETS.get(params.get("preset") or "h264_standard") or {{}}).get("label") or ""
    if job_type in ("audio", "extract"):
        return (AUDIO_PRESETS.get(params.get("audio_preset") or "wav_pcm") or {{}}).get("label") or ""
    return job_type


# Cadences proposées. Convention des Réglages → Vidéo : l'entrelacé compte les CHAMPS
# (« 50i » = 50 champs = 25 images/s).
CADENCES = ["23.976p", "24p", "25p", "29.97p", "30p", "50p", "59.94p", "60p", "50i", "59.94i"]
_NTSC = {{"23.976": Fraction(24000, 1001), "29.97": Fraction(30000, 1001), "59.94": Fraction(60000, 1001)}}

# Priorité d'un job : la file sert la plus haute d'abord, puis l'ordre d'arrivée. Elle ne
# préempte PAS un job déjà lancé.
PRIORITIES = {{"urgent": 20, "high": 10, "normal": 0, "low": -10}}

AUDIO_LAYOUTS = ("auto", "tracks", "mono", "stereo", "poly", "none")
LOUDNESS_TARGET = -23.0   # EBU R128
TRUE_PEAK_MAX   = -1.0    # dBTP (EBU R128 s1)

JOB_TYPES  = ("video", "audio", "extract", "slate")
MEDIA_EXTS = (".mp4", ".mkv", ".mov", ".mxf", ".avi", ".ts", ".m2ts",
              ".mp3", ".wav", ".aac", ".flac", ".ogg", ".m4a", ".opus")


class PlanError(Exception):
    """Job impossible tel que demandé — le message est montré tel quel à l'opérateur."""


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
    # 0.6.0 : `info` = ce que le job a RÉELLEMENT fait (plan vidéo/audio, loudness mesurée,
    # écarts à la demande). Une base d'avant la colonne la reçoit ici.
    cols = {{r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}}
    if "info" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN info TEXT")
    # 0.7.0 : priorité (file servie par priorité puis arrivée) ; début d'exécution (la « durée »
    # affichée comptait l'attente en file : 31 min pour un job annulé avant d'avoir démarré).
    if "priority" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    if "started_at" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN started_at TEXT")
    conn.commit()
    return conn

def _db_exec(sql, args=()):
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(sql, args)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

def _db_rows(sql, args=()):
    with _db_lock:
        conn = _db()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")

def _get_setting(key, default=None):
    try:
        rows = _db_rows("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default
    except Exception:
        return default

def _set_setting(key, value):
    _db_exec("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             (key, json.dumps(value)))


def _output_meta():
    """Métadonnées des sorties en vigueur : le réglage enregistré (dict, ou texte hérité) s'il
    existe, sinon l'amorce du déploiement."""
    saved = _get_setting("output_meta")
    return _parse_meta(saved) if saved is not None else dict(LEGACY_OUTPUT_META)


# ─── Sécurité chemin ──────────────────────────────────────────────────────────
def _is_ext(rel):
    rel = rel or ""
    return rel == EXT_ROOT or rel.startswith(EXT_ROOT + "/")


def _safe(rel, allow_ext=False):
    """Résout rel sous MEDIA_ROOT ; lève ValueError si path-traversal. `allow_ext` : une ENTRÉE
    peut aussi être un chemin absolu sous /mnt/ext (dossier réseau) — jamais une sortie, le
    montage est en lecture seule."""
    rel = rel or ""
    if allow_ext and _is_ext(rel):
        root = os.path.realpath(EXT_ROOT)
        target = os.path.realpath(rel)
    else:
        root = os.path.realpath(MEDIA_ROOT)
        target = os.path.realpath(os.path.join(MEDIA_ROOT, rel.lstrip("/")))
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("path traversal refusé")
    return target


# ─── Analyse de la source (ffprobe) ───────────────────────────────────────────
def _rate(s):
    try:
        f = Fraction(str(s))
        return f if f > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _detect_scan(path, seek=0.0):
    """Balayage DÉTECTÉ par le filtre idet sur ~200 images, quand le conteneur ne le déclare
    pas (`field_order` absent : un fichier du corpus OMV l'est). Rend 'p', 'tff' ou 'bff'."""
    try:
        cmd = ["ffmpeg", "-hide_banner", "-nostats"]
        if seek:
            cmd += ["-ss", "%.3f" % seek]
        cmd += ["-i", path, "-map", "0:v:0", "-frames:v", "200", "-vf", "idet", "-f", "null", "-"]
        out = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             universal_newlines=True, timeout=120).stderr
        m = re.findall(r"Multi frame detection: TFF:\s*(\d+)\s+BFF:\s*(\d+)\s+Progressive:\s*(\d+)", out)
        if not m:
            return None
        tff, bff, prog = (int(x) for x in m[-1])
        if tff + bff <= prog:
            return "p"
        return "tff" if tff >= bff else "bff"
    except Exception:
        return None


def _probe(path, detect=False):
    """Résumé exploitable d'un fichier : conteneur, durée, 1re vidéo, pistes audio."""
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
        stderr=subprocess.DEVNULL, timeout=30)
    d = json.loads(out)
    fmt = d.get("format") or {{}}
    res = {{"container": fmt.get("format_name"), "duration": None, "video": None, "audio": [],
           "size": int(fmt.get("size") or 0)}}
    try:
        res["duration"] = float(fmt.get("duration"))
    except (TypeError, ValueError):
        pass
    for st in d.get("streams") or []:
        kind = st.get("codec_type")
        if kind == "video" and res["video"] is None and not (st.get("disposition") or {{}}).get("attached_pic"):
            rate = _rate(st.get("r_frame_rate")) or _rate(st.get("avg_frame_rate"))
            fo = st.get("field_order") or ""
            scan = {{"progressive": "p", "tt": "tff", "tb": "tff", "bb": "bff", "bt": "bff"}}.get(fo)
            res["video"] = {{
                "codec": st.get("codec_name"), "profile": st.get("profile"),
                "width": st.get("width"), "height": st.get("height"),
                "pix_fmt": st.get("pix_fmt"), "rate": str(rate) if rate else None,
                "fps": float(rate) if rate else None,
                "field_order": fo or None, "scan": scan, "scan_detected": False,
                "color_space": st.get("color_space"), "color_primaries": st.get("color_primaries"),
                "color_transfer": st.get("color_transfer"),
            }}
        elif kind == "audio":
            res["audio"].append({{"codec": st.get("codec_name"), "channels": int(st.get("channels") or 0),
                                 "sample_rate": int(st.get("sample_rate") or 0),
                                 "bits": int(st.get("bits_per_raw_sample") or st.get("bits_per_sample") or 0),
                                 "language": (st.get("tags") or {{}}).get("language")}})
    v = res["video"]
    if detect and v and v["scan"] is None:
        v["scan"] = _detect_scan(path)
        v["scan_detected"] = v["scan"] is not None
    return res


# ─── Paramètres de job ────────────────────────────────────────────────────────
def _parse_priority(v):
    """« urgent » / « high » / « normal » / « low », ou l'entier correspondant."""
    if v in (None, ""):
        return 0
    s = str(v).strip().lower()
    if s in PRIORITIES:
        return PRIORITIES[s]
    try:
        n = int(float(s))
    except ValueError:
        raise PlanError("priorité « %s » inconnue (%s)" % (v, ", ".join(PRIORITIES)))
    if n not in PRIORITIES.values():
        raise PlanError("priorité %d inconnue (%s)" % (n, ", ".join("%s=%d" % kv for kv in PRIORITIES.items())))
    return n


def _parse_time(v):
    """Point d'entrée/sortie : secondes (« 12.5 »), « MM:SS(.ms) » ou « HH:MM:SS(.ms) ».
    Le timecode à images (« HH:MM:SS:FF ») est REFUSÉ plutôt que deviné : le nombre d'images
    par seconde de la source n'est pas celui de l'opérateur."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v >= 0 else None
    s = str(v).strip()
    parts = s.split(":")
    if len(parts) > 3:
        raise PlanError("point « %s » : timecode à images non pris en charge, donner HH:MM:SS.ms" % s)
    try:
        t = 0.0
        for p in parts:
            t = t * 60 + float(p)
    except ValueError:
        raise PlanError("point « %s » illisible (secondes ou HH:MM:SS.ms)" % s)
    if t < 0:
        raise PlanError("point « %s » négatif" % s)
    return t


def _parse_cadence(params, src_interlaced):
    """→ (images/s en Fraction, entrelacé) ou None (= cadence de la source).
    `cadence` (« 50i », « 25p »…) fait foi. L'ancien `fps` seul (< 0.6.0, watchfolders et
    macros existants) passait à `-r` : c'était un nombre d'IMAGES/s, balayage inchangé."""
    cad = str(params.get("cadence") or "").strip().lower()
    if cad:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([pi])", cad)
        if not m:
            raise PlanError("cadence « %s » illisible (ex. 25p, 50i, 59.94i)" % cad)
        num, scan = m.group(1), m.group(2)
        rate = _NTSC.get(num) or Fraction(num)
        if scan == "i":
            return rate / 2, True
        return rate, False
    fps = params.get("fps")
    if fps not in (None, "", 0, "0"):
        s = str(fps).strip()
        return (_NTSC.get(s) or Fraction(s)), bool(src_interlaced)
    return None


def _fmt_rate(r):
    f = float(r)
    return ("%d" % round(f)) if abs(f - round(f)) < 1e-6 else ("%.3f" % f).rstrip("0").rstrip(".")


def _fmt_format(w, h, frames, interlaced):
    """« 1080i50 » / « 720p50 » — nom de format du métier (l'entrelacé en CHAMPS)."""
    if not frames:
        return "%d×%d" % (w, h)
    return "%d%s%s" % (h, "i" if interlaced else "p", _fmt_rate(frames * 2 if interlaced else frames))


def _matrix_for(h, tagged=None):
    """Matrice YUV : celle déclarée par la source, sinon déduite de la hauteur."""
    if tagged in ("bt709", "bt470bg", "smpte170m"):
        return "bt601" if tagged != "bt709" else "bt709"
    return "bt709" if (h or 0) > 576 else "bt601"


def _color_tags(h):
    """Filtre qui ÉTIQUETTE la colorimétrie de sortie (ne convertit rien : la conversion de
    matrice est faite par scale). Par filtre et non par options d'encodeur : avec ffmpeg 7.1,
    `-color_primaries` & co. sont écrasés par les propriétés des images — mesuré le 2026-10-11,
    sortie x264 « bt709,unknown,unknown » au lieu des trois tags."""
    if h > 576:
        prim, trc, mat = "bt709", "bt709", "bt709"
    elif h in (480, 486):
        prim, trc, mat = "smpte170m", "smpte170m", "smpte170m"
    else:
        prim, trc, mat = "bt470bg", "bt709", "bt470bg"
    return "setparams=color_primaries=%s:color_trc=%s:colorspace=%s:range=tv" % (prim, trc, mat)


# ─── Plan vidéo ───────────────────────────────────────────────────────────────
def _target_size(preset, src_w, src_h, req_w, req_h, notes):
    want_w, want_h = (req_w, req_h) if (req_w and req_h) else (src_w, src_h)
    if preset.get("max_h") and not (req_w and req_h) and src_h:
        # Hauteur plafonnée, JAMAIS agrandie ; largeur paire au même rapport (`scale` garde le
        # rapport d'affichage d'une source anamorphique par l'aspect des pixels).
        h = min(int(preset["max_h"]), src_h) // 2 * 2
        return max(2, int(round(h * src_w / float(src_h) / 2)) * 2), h
    sizes = preset.get("sizes")
    if not sizes:
        return want_w, want_h
    for w, h in sizes:
        if h == want_h:
            if (w, h) != (want_w, want_h):
                notes.append("%s impose %d×%d (format normatif)" % (preset["label"], w, h))
            return w, h
    allowed = " ou ".join("%d×%d" % s for s in sizes)
    if req_w and req_h:
        raise PlanError("%s : %s seulement (demandé %d×%d)" % (preset["label"], allowed, req_w, req_h))
    w, h = sizes[0]
    notes.append("source %d×%d mise à l'échelle en %d×%d (format normatif de %s)"
                 % (src_w, src_h, w, h, preset["label"]))
    return w, h


def _note_fps(notes, have, want):
    """Le filtre fps DOUBLE ou SUPPRIME des images : c'est une conversion de cadence sans
    interpolation, et l'opérateur doit le savoir (60 → 50 saccade)."""
    notes.append("cadence convertie %s → %s images/s par %s d'images" % (
        _fmt_rate(have), _fmt_rate(want), "suppression" if want < have else "répétition"))


# Formats ffmpeg porteurs d'une couche alpha (ou d'une palette qui peut en avoir une : GIF, PNG
# indexé). Lu sur le `pix_fmt` de l'analyse : yuva*, gbrap*, ya*, et les RGB empaquetés à 4 composantes.
_ALPHA_PIX = re.compile(r"^(yuva|gbrap|ya\d|argb|rgba|abgr|bgra|pal8)")


def _has_alpha(pix_fmt):
    return bool(pix_fmt) and bool(_ALPHA_PIX.match(str(pix_fmt)))


def _plan_video(preset, probe, params, notes):
    """→ (filtres vidéo, options d'encodage, description). Lève PlanError."""
    v = probe.get("video")
    if not v:
        raise PlanError("aucune piste vidéo dans la source")
    src_w, src_h = int(v["width"] or 0), int(v["height"] or 0)
    src_rate = _rate(v.get("rate")) or Fraction(25)
    # Balayage source : forcé par l'opérateur, sinon déclaré, sinon DÉTECTÉ (idet).
    forced = str(params.get("src_scan") or "auto").lower()
    src_scan = forced if forced in ("p", "tff", "bff") else v.get("scan")
    if src_scan is None:
        src_scan = "p"
        notes.append("balayage source non déclaré et non détecté : traité comme progressif")
    elif forced not in ("p", "tff", "bff") and v.get("scan_detected"):
        notes.append("balayage source non déclaré, détecté %s (idet)" % ("progressif" if src_scan == "p" else src_scan.upper()))
    src_i = src_scan in ("tff", "bff")

    cad = _parse_cadence(params, src_i)
    if cad is None:
        dst_rate, dst_i = src_rate, src_i
        if src_i and not preset["interlace"]:
            dst_i = False
            notes.append("%s ne code pas l'entrelacé : source désentrelacée à %s images/s"
                         % (preset["label"], _fmt_rate(dst_rate)))
    else:
        dst_rate, dst_i = cad
        if dst_i and not preset["interlace"]:
            raise PlanError("%s ne code pas l'entrelacé — choisir une cadence progressive, "
                            "ou DNxHD / ProRes / XDCAM / AVC-Intra pour du 1080i" % preset["label"])

    req_w = int(params.get("width") or 0)
    req_h = int(params.get("height") or 0)
    dst_w, dst_h = _target_size(preset, src_w, src_h, req_w, req_h, notes)
    if dst_i and (dst_h % 2):
        raise PlanError("hauteur %d impaire : impossible en entrelacé" % dst_h)
    resize = (dst_w, dst_h) != (src_w, src_h)

    vf = []
    if forced in ("tff", "bff"):
        vf.append("setfield=%s" % forced)
    elif forced == "p" and v.get("scan") in ("tff", "bff"):
        vf.append("setfield=prog")

    passthrough_i = (src_i and dst_i and not resize and dst_rate == src_rate and src_scan == "tff")
    rate = src_rate                     # cadence (images/s progressives) au fil de la chaîne
    if src_i and not passthrough_i:
        # Désentrelacer au rythme des CHAMPS quand la sortie a besoin de mouvement à cette
        # cadence (entrelacé à refaire, ou progressif plus rapide que les images source),
        # sinon une image par image.
        by_field = dst_i or dst_rate > src_rate
        vf.append("bwdif=mode=%s:parity=auto" % ("send_field" if by_field else "send_frame"))
        rate = src_rate * 2 if by_field else src_rate
    if resize:
        vf.append("scale=%d:%d:in_color_matrix=%s:out_color_matrix=%s"
                  % (dst_w, dst_h, _matrix_for(src_h, v.get("color_space")), _matrix_for(dst_h)))
    if dst_i:
        if passthrough_i:
            pass
        elif not src_i and rate == dst_rate:
            # Même nombre d'images : segmented frame (PsF) — l'image reste entière, on la
            # code en deux champs. Interpoler du mouvement inventerait des champs.
            vf.append("setfield=tff")
            notes.append("source progressive %s codée en entrelacé à cadence égale (PsF)" % _fmt_rate(rate))
        else:
            if rate != dst_rate * 2:
                vf.append("fps=%s" % (dst_rate * 2))
                _note_fps(notes, rate, dst_rate * 2)
            vf.append("interlace=scan=tff")
            vf.append("setfield=tff")
    elif rate != dst_rate:
        vf.append("fps=%s" % dst_rate)
        _note_fps(notes, rate, dst_rate)

    pix = preset["pix_fmt"]
    if preset.get("alpha_pix_fmt") and _has_alpha(v.get("pix_fmt")):
        pix = preset["alpha_pix_fmt"]
        notes.append("alpha de la source conservé (%s)" % pix)
    enc = ["-c:v", preset["codec"]] + list(preset.get("args") or []) + ["-pix_fmt", pix]
    if preset.get("gop_s"):
        # Une image clé toutes les `gop_s` secondes, à intervalle FIXE (pas de clé sur changement de plan).
        g = str(max(1, int(round(float(dst_rate) * preset["gop_s"]))))
        enc += ["-g", g, "-keyint_min", g, "-sc_threshold", "0"]
    if dst_i:
        enc += ["-flags", "+ildct+ilme", "-top", "1", "-field_order", "tt"]
    vf.append(_color_tags(dst_h))
    desc = "%s → %s %s" % (_fmt_format(src_w, src_h, src_rate, src_i),
                           _fmt_format(dst_w, dst_h, dst_rate, dst_i), preset["label"])
    return vf, enc, desc


# ─── Plan audio ───────────────────────────────────────────────────────────────
def _channels(probe):
    return [a["channels"] or 1 for a in probe.get("audio") or []]


def _stereo_chain(chs):
    """Programme stéréo = les DEUX PREMIERS canaux de la source, quelle que soit la façon dont
    ils sont rangés (une piste stéréo, deux pistes mono, une piste 8 canaux)."""
    if chs[0] >= 2:
        return "[0:a:0]pan=stereo|c0=c0|c1=c1"
    if len(chs) >= 2:
        return "[0:a:0][0:a:1]amerge=inputs=2,pan=stereo|c0=c0|c1=c1"
    return "[0:a:0]pan=stereo|c0=c0|c1=c0"


def _audio_chains(layout, chs):
    """→ (graphes préalables, chaînes de filtre une par piste de sortie, sans label final)."""
    if layout == "stereo":
        return [], [_stereo_chain(chs)]
    if layout == "tracks":
        return [], ["[0:a:%d]anull" % i for i in range(len(chs))]
    if layout == "poly":
        if len(chs) == 1:
            return [], ["[0:a:0]anull"]
        return [], ["%samerge=inputs=%d" % ("".join("[0:a:%d]" % i for i in range(len(chs))), len(chs))]
    if layout == "mono":
        pre, chains = [], []
        for i, c in enumerate(chs):
            if c == 1:
                chains.append("[0:a:%d]anull" % i)
                continue
            labels = ["s%d_%d" % (i, k) for k in range(c)]
            pre.append("[0:a:%d]asplit=%d%s" % (i, c, "".join("[%s]" % l for l in labels)))
            chains += ["[%s]pan=mono|c0=c%d" % (labels[k], k) for k in range(c)]
        return pre, chains
    raise PlanError("disposition audio « %s » inconnue" % layout)


def _plan_audio(layout, chs, codec, bitrate, gain_db, single_stream, lossless, notes, max_channels=0):
    """→ (filter_complex audio [parties], maps, options d'encodage, description).
    `single_stream` : le conteneur n'a qu'UNE piste (WAV, MP3, M4A…)."""
    n_ch = sum(chs)
    if not chs or layout == "none":
        if not chs and layout not in ("none",):
            notes.append("source sans audio")
        return [], [], ["-an"], "sans audio"
    if single_stream and layout in ("tracks", "mono") and (len(chs) > 1 or layout == "mono" and n_ch > 1):
        new = "poly" if lossless else "stereo"
        notes.append("%s : une seule piste possible — %s" % (
            "conteneur", "tous les canaux dans une piste polyphonique" if new == "poly" else "programme stéréo (2 premiers canaux)"))
        layout = new
    if layout == "poly" and not lossless and n_ch > 2:
        notes.append("codec avec perte : programme stéréo (2 premiers canaux) au lieu de %d canaux" % n_ch)
        layout = "stereo"
    if layout == "poly" and max_channels and n_ch > max_channels:
        raise PlanError("%s : %d canaux au plus, la source en a %d — choisir WAV, ou le programme stéréo"
                        % (codec.upper(), max_channels, n_ch))
    pre, chains = _audio_chains(layout, chs)
    post = "aresample=48000"
    if gain_db:
        post += ",volume=%.2fdB" % gain_db
    parts = list(pre)
    maps = []
    for i, ch in enumerate(chains):
        parts.append("%s,%s[a%d]" % (ch, post, i))
        maps += ["-map", "[a%d]" % i]
    enc = ["-c:a", codec, "-ar", "48000"]
    if bitrate:
        enc += ["-b:a", bitrate]
    names = {{"tracks": "piste(s) telle(s) quelle(s)", "mono": "piste(s) mono", "stereo": "piste stéréo",
             "poly": "piste polyphonique"}}
    desc = "%d %s, %s 48 kHz (source : %d piste(s), %d canaux)" % (len(chains), names[layout], codec,
                                                                     len(chs), n_ch)
    return parts, maps, enc, desc


# ─── Loudness (EBU R128) ──────────────────────────────────────────────────────
def _measure_loudness(inp, chs, seek_args, proc_cb=None, threads=None):
    """Mesure intégrée + crête vraie du PROGRAMME (2 premiers canaux). → (I LUFS, TP dBTP)."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats"] + seek_args + (
        ["-threads", str(int(threads))] if threads else []) + ["-i", inp,
           "-filter_complex", _stereo_chain(chs) + ",ebur128=peak=true[o]",
           "-map", "[o]", "-f", "null", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True)
    if proc_cb:
        proc_cb(proc)
    _, err = proc.communicate()
    if proc.returncode != 0:
        raise PlanError("mesure de loudness en échec : %s" % (err.strip().splitlines() or ["?"])[-1])
    summary = err[err.rfind("Summary:"):] if "Summary:" in err else err
    mi = re.findall(r"I:\s+(-?[\d.]+|-inf)\s+LUFS", summary)
    mp = re.findall(r"Peak:\s+(-?[\d.]+|-inf)\s+dBFS", summary)
    if not mi:
        raise PlanError("mesure de loudness illisible")
    lufs = float(mi[-1])
    peak = float(mp[-1]) if mp else None
    return lufs, peak


def _loudness_gain(lufs, peak, notes):
    if lufs <= -70:
        notes.append("loudness : programme silencieux (%.1f LUFS), aucun gain appliqué" % lufs)
        return 0.0
    gain = LOUDNESS_TARGET - lufs
    if peak is not None and peak + gain > TRUE_PEAK_MAX:
        capped = TRUE_PEAK_MAX - peak
        notes.append("loudness : gain plafonné par la crête vraie (%.1f dBTP) — sortie à %.1f LUFS au lieu de %.0f"
                     % (peak, lufs + capped, LOUDNESS_TARGET))
        gain = capped
    return round(gain, 2)


# ─── Construction de la commande ──────────────────────────────────────────────
def _color(v, default):
    """Couleur ffmpeg (« black », « #1a1a1a », « 0x1a1a1a ») — rien d'autre n'entre dans le graphe."""
    v = str(v or "").strip()
    if not v:
        return default
    if not re.fullmatch(r"#?[A-Za-z0-9]{{1,32}}(@[0-9.]+)?", v):
        raise PlanError("couleur « %s » invalide" % v)
    return v


def _want_loudness(params):
    v = params.get("loudness")
    return v is True or str(v).strip().lower() in ("1", "true", "on", "r128", "oui", "yes")


def _seek_args(params):
    t_in = _parse_time(params.get("in_point"))
    t_out = _parse_time(params.get("out_point"))
    if t_in is not None and t_out is not None and t_out <= t_in:
        raise PlanError("point de sortie avant le point d'entrée")
    args = []
    if t_in:
        args += ["-ss", "%.3f" % t_in]
    if t_out is not None:
        args += ["-to", "%.3f" % t_out]
    return args, (t_in or 0.0), t_out


def _audio_spec(job_type, params):
    """→ (codec, bitrate, layout demandé, conteneur mono-piste, sans perte, canaux max)."""
    layout = str(params.get("audio") or "auto").lower()
    if layout not in AUDIO_LAYOUTS:
        raise PlanError("disposition audio « %s » inconnue (%s)" % (layout, ", ".join(AUDIO_LAYOUTS)))
    if job_type == "video":
        p = VIDEO_PRESETS[params["_preset"]]
        if layout == "auto":
            layout = p["layout"]
        if p["audio"] == "pcm":
            return "pcm_s24le", None, layout, False, True, 0
        return "aac", p.get("abitrate") or "192k", layout, False, False, 0
    if job_type == "slate":
        return "aac", "192k", ("stereo" if layout == "auto" else layout), False, False, 0
    ap = AUDIO_PRESETS[params["_audio_preset"]]
    if layout == "auto":
        layout = "poly" if ap["lossless"] else "stereo"
    return ap["codec"], ap.get("bitrate"), layout, True, ap["lossless"], ap.get("max_channels", 0)


def _resolve_presets(job_type, params):
    """Clé de preset validée (une clé inconnue est REFUSÉE — un repli silencieux sur
    « H.264 standard » livrait autre chose que ce qui était demandé)."""
    p = dict(params)
    if job_type == "video":
        key = p.get("preset") or "h264_standard"
        if key not in VIDEO_PRESETS:
            raise PlanError("preset vidéo « %s » inconnu" % key)
        p["_preset"] = key
    elif job_type in ("audio", "extract"):
        key = p.get("audio_preset") or ("wav_pcm" if job_type == "extract" else "aac_192")
        if key not in AUDIO_PRESETS:
            raise PlanError("preset audio « %s » inconnu" % key)
        p["_audio_preset"] = key
    return p


def _build(job_type, inp, out, params, probe, gain_db=0.0):
    """→ (commande ffmpeg, infos). Pure : aucune exécution (sauf idet via _probe en amont)."""
    params = _resolve_presets(job_type, params)
    notes = []
    seek, t_in, t_out = _seek_args(params)
    chs = _channels(probe)
    codec, abr, layout, single, lossless, max_ch = _audio_spec(job_type, params)
    cmd = ["ffmpeg", "-hide_banner", "-y", "-nostdin", "-progress", "pipe:1", "-nostats"]
    info = {{"notes": notes}}
    if job_type == "slate":
        w = int(params.get("width") or 1920)
        h = int(params.get("height") or 1080)
        fps = params.get("fps") or 25
        bg = _color(params.get("bg_color"), "black")
        fg = _color(params.get("fg_color"), "white")
        size = int(params.get("font_size") or 72)
        if not chs:
            raise PlanError("la source n'a pas d'audio")
        # Le texte passe par un FICHIER : l'échapper dans le graphe de filtres échouait sur la
        # première apostrophe (« l'essai » → « Error parsing global options »).
        text = str(params.get("text") or "")
        tf = "/tmp/tc_slate_%s.txt" % hashlib.sha1(text.encode()).hexdigest()[:16]
        with open(tf, "w") as f:
            f.write(text)
        drawtext = ("drawtext=textfile=%s:expansion=none:fontcolor=%s:fontsize=%d"
                    ":x=(w-text_w)/2:y=(h-text_h)/2,%s" % (tf, fg, size, _color_tags(h)))
        aparts, amaps, aenc, adesc = _plan_audio(layout, chs, codec, abr, gain_db, False, False, notes)
        # -ss/-to portent sur l'entrée AUDIO (index 1) : la mire est une source infinie.
        cmd += ["-f", "lavfi", "-i", "color=c=%s:s=%dx%d:r=%s" % (bg, w, h, fps)] + seek + ["-i", inp]
        aparts = [p.replace("[0:a:", "[1:a:") for p in aparts]
        cmd += ["-filter_complex", ";".join(["[0:v]%s[v]" % drawtext] + aparts),
                "-map", "[v]"] + amaps
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p"]
        cmd += aenc + ["-shortest", out]
        info.update(video="mire %d×%d %s i/s" % (w, h, fps), audio=adesc)
        return cmd, info
    cmd += seek + ["-i", inp]
    parts, maps, venc = [], [], []
    if job_type == "video":
        preset = VIDEO_PRESETS[params["_preset"]]
        vf, venc, vdesc = _plan_video(preset, probe, params, notes)
        if vf:
            parts.append("[0:v:0]%s[v]" % ",".join(vf))
            maps += ["-map", "[v]"]
        else:
            maps += ["-map", "0:v:0"]
        info["video"] = vdesc
    elif not chs:
        raise PlanError("la source n'a pas d'audio")
    aparts, amaps, aenc, adesc = _plan_audio(layout, chs, codec, abr, gain_db, single, lossless, notes, max_ch)
    parts += aparts
    maps += amaps
    info["audio"] = adesc
    if parts:
        cmd += ["-filter_complex", ";".join(parts)]
    cmd += maps + venc + aenc
    if job_type == "video":
        cmd += ["-map_metadata", "0"]
    preset = (VIDEO_PRESETS.get(params.get("_preset")) if job_type == "video"
              else AUDIO_PRESETS.get(params.get("_audio_preset"))) or {{}}
    if preset.get("faststart"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(out)
    return cmd, info


def _output_ext(job_type, params):
    if job_type == "video":
        p = VIDEO_PRESETS.get(params.get("preset") or "h264_standard") or {{}}
        return p.get("ext", ".mp4")
    if job_type in ("audio", "extract"):
        p = AUDIO_PRESETS.get(params.get("audio_preset") or "wav_pcm") or {{}}
        return p.get("ext", ".wav")
    return ".mp4"


_reserved = set()          # sorties promises à un job EN COURS (pas encore sur disque)
_reserved_lock = threading.Lock()


def _reserve_output(path, overwrite=False):
    """Jamais d'écrasement silencieux : « nom.ext » pris → « nom_1.ext », « nom_2.ext »…
    « Pris » = sur disque OU réservé par un job parallèle : deux jobs sur la même source
    choisissaient le même nom, et le second échouait au renommage (relevé 2026-10-11)."""
    base, ext = os.path.splitext(path)
    with _reserved_lock:
        cand, i = path, 0
        while cand in _reserved or (not overwrite and os.path.exists(cand)):
            i += 1
            cand = "%s_%d%s" % (base, i, ext)
        _reserved.add(cand)
        return cand


# CODE DU MÉDIA ET VERSION dans le nom de fichier (règles du 2026-10-12 et du 2026-10-16,
# docs/chantiers/MEDIAS_REGISTRE.md) : une sortie est une VERSION du média SOURCE, pas un nouveau
# média — MÊME code que la source, la clé de version en suffixe :
# `clip__a1b2c3.mov` → `clip__a1b2c3_h264.mp4`. Le code (6 caractères hexadécimaux de l'identité,
# la longueur que porte déjà la source) passe à 8 si un AUTRE média occupe le nom. Le même job
# refait (même source, même version) retrouve SON fichier : il est remplacé, pas doublé. Sans code :
# un proxy de la ferme (nom imposé par la base). MÊME règle que app/media_naming.py, vérifiée par
# tests/verif_code_media_nom.py — changer les deux ensemble.
_CODE_RE = re.compile(r"^(.+?)__([0-9a-f]{{8}}|[0-9a-f]{{6}})(?:(_[va]\d{{1,3}}|_proxy)|_[a-z][a-z0-9]{{0,15}})?(\.[^./]{{1,8}})?$")
_VERSION_ATTR_RE = re.compile(r'<media\b[^>]*?\bversion="([^"]+)"')


def _strip_code(name):
    """Nom sans le code du média ni la clé de version qui le suit (piste Avid et `_proxy` gardés)."""
    m = _CODE_RE.match(name)
    return (m.group(1) + (m.group(3) or "") + (m.group(4) or "")) if m else name


def _code_in(name, mid):
    """Code de `mid` que porte déjà `name` (6 ou 8 caractères), "" sinon."""
    m = _CODE_RE.match(os.path.basename(name or ""))
    return m.group(2) if m and mid.replace("-", "").lower().startswith(m.group(2)) else ""


def _coded(path, mid, n=6, version=None):
    d, b = os.path.split(path)
    stem, ext = os.path.splitext(_strip_code(b))
    tail = "_" + version if version and version != "original" else ""
    out = "%s__%s%s%s" % (stem, mid.replace("-", "").lower()[:n], tail, ext)
    return os.path.join(d, out) if d else out


def _sidecar_id(path):
    try:
        with open(path + ".xml", "r", encoding="utf-8", errors="replace") as f:
            m = _ID_RE.search(f.read(65536))
        return m.group(1) if m else ""
    except OSError:
        return ""


def _sidecar_ident(path):
    """(identité, version) écrites dans le sidecar de `path` ; ("", "") sans sidecar lisible."""
    try:
        with open(path + ".xml", "r", encoding="utf-8", errors="replace") as f:
            txt = f.read(65536)
    except OSError:
        return "", ""
    m, v = _ID_RE.search(txt), _VERSION_ATTR_RE.search(txt)
    return (m.group(1) if m else ""), (v.group(1) if v else "original")


def _reserve_coded(path, mid, version=None, n0=6):
    """Comme _reserve_output, pour le nom CODÉ de la version `version` du média `mid` : code à
    `n0` (celui de la source), à 8 si le nom est pris (sur disque par un autre média ou une autre
    version, ou réservé par un job parallèle), puis suffixe en dernier recours. Le fichier de CETTE
    version de CE média déjà là : le même nom (le job refait le remplace)."""
    with _reserved_lock:
        for n in sorted({{n0, 8}}):
            cand = _coded(path, mid, n, version)
            if cand not in _reserved and (not os.path.exists(cand)
                                          or _sidecar_ident(cand) == (mid, version or "original")):
                _reserved.add(cand)
                return cand
    return _reserve_output(_coded(path, mid, 8, version))


def _derived_id(src_mid, key):
    """Identité de la NOUVELLE FICHE (`as: asset`) tirée de son original et de la clé du préréglage :
    stable — le même job refait retrouve et remplace sa sortie au lieu d'en créer une autre. Même
    recette que app/media_naming.py:derived_id (l'aperçu de l'orchestrateur en dépend)."""
    import uuid as _uuid
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, "bobi-media-derived:%s:%s" % (src_mid, key)))


def _media_identity(inp, params):
    """(identité du média SOURCE, longueur de son code) : l'identité de la source (posée par
    l'orchestrateur, ou lue dans son sidecar). Source sans identité (dossier de dépôt, partage) :
    une identité TIRÉE DE SON EMPREINTE (uuid5) — stable, donc le même job refait retrouve sa
    sortie ; la base des médias rattache la sortie au média de cette empreinte s'il existe."""
    import uuid as _uuid
    mid = _source_media_id(inp, params)
    if not mid:
        fp = (params.get("_farm_src") or {{}}).get("fingerprint") or ""
        if not fp and not _is_farm_url(inp):
            try:
                fp = _fingerprint(inp)
            except OSError:
                fp = ""
        mid = str(_uuid.uuid5(_uuid.NAMESPACE_URL, "bobi-media-fp:" + fp)) if fp else str(_uuid.uuid4())
    code = _code_in(params.get("_farm_src_name") or inp, mid)
    return mid, (len(code) if code else 6)


def _release_output(path):
    with _reserved_lock:
        _reserved.discard(path)


def _rel_media(path):
    return os.path.relpath(path, os.path.realpath(MEDIA_ROOT))


# ─── Job worker ───────────────────────────────────────────────────────────────
_running_procs = {{}}   # {{job_id: proc}}
_procs_lock    = threading.Lock()
_cancelled     = set()
_phase         = {{}}   # {{job_id: "analyse" | "loudness" | "encodage"}} — en mémoire, exposé par /jobs
_claim_lock    = threading.Lock()
_active        = set()   # jobs pris par un worker (le compte qui borne le parallélisme)
_live          = {{}}      # {{job_id: statistiques ffmpeg en direct + fin du journal}} — en mémoire
_limit         = 1       # jobs simultanés, cf. _load_limit


def _load_limit():
    global _limit
    v = _get_setting("max_concurrent")
    if v is None:
        v = CONFIG.get("max_concurrent") or 1
    try:
        _limit = max(1, min(POOL_MAX, int(v)))
    except (TypeError, ValueError):
        _limit = 1
    return _limit


def _set_limit(n):
    """Baisser la limite ne coupe aucun job lancé : les jobs en cours finissent, la file attend."""
    global _limit
    n = int(n)
    if not 1 <= n <= POOL_MAX:
        raise PlanError("jobs simultanés : entre 1 et %d" % POOL_MAX)
    _set_setting("max_concurrent", n)
    _limit = n
    log("jobs simultanés : %d" % n)
    return n


def _usable_cpus():
    """Cœurs que ce conteneur peut RÉELLEMENT occuper : son cpuset (cœurs réservés, ou pool partagé
    du nœud), borné par le quota `--cpus` s'il y en a un. `os.cpu_count()` compte ceux de l'HÔTE."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()[:2]
        if quota != "max":
            n = min(n, max(1, -(-int(quota) // int(period))))
    except (OSError, ValueError):
        pass
    return max(1, n)


def _threads_per_job(usable=None, limit=None):
    """Part de cœurs d'UN job : cœurs utilisables ÷ jobs simultanés autorisés. Sans borne, chaque
    ffmpeg lance autant de threads que le conteneur voit de cœurs — 8 jobs sur 32 cœurs, c'est
    ~800 threads qui se disputent les caches au lieu de se partager les cœurs."""
    usable = usable or _usable_cpus()
    limit = limit or _limit
    return max(1, usable // max(1, limit))


def _apply_threads(cmd, n):
    """Borne une commande ffmpeg à `n` threads : décodage (avant chaque `-i`), filtres (global),
    encodage (avant la sortie, dernier argument). x265 a son propre pool, ignoré par `-threads`."""
    n = str(int(n))
    out = [cmd[0], "-filter_threads", n]
    for a in cmd[1:-1]:
        if a == "-i":
            out += ["-threads", n]
        out.append(a)
    out += ["-threads", n]
    if "libx265" in cmd:
        out += ["-x265-params", "pools=" + n]
    out.append(cmd[-1])
    return out


def _set_job(job_id, **cols):
    keys = list(cols)
    _db_exec("UPDATE jobs SET %s WHERE id=?" % ", ".join("%s=?" % k for k in keys),
             tuple(cols[k] for k in keys) + (job_id,))


def _claim_job():
    with _claim_lock:
        if len(_active) >= _limit:
            return None
        rows = _db_rows("SELECT * FROM jobs WHERE status='pending' ORDER BY priority DESC, id LIMIT 1")
        if not rows:
            return None
        job = rows[0]
        _set_job(job["id"], status="running", progress=0, error=None, started_at=_now())
        _active.add(job["id"])
        return job


def _run_ffmpeg(job_id, cmd, total_s, p0=0.0, p1=1.0):
    """Lance ffmpeg, suit la progression sur [p0, p1]. → (rc, 30 dernières lignes de stderr)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    with _procs_lock:
        _running_procs[job_id] = proc
    stderr_lines = []
    live = _live.setdefault(job_id, {{}})
    live.update(total_s=total_s, log=stderr_lines, encode_started=time.time())
    snap = {{}}

    def _read_stderr():
        for ln in proc.stderr:
            stderr_lines.append(ln.rstrip())
            del stderr_lines[:-30]
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_err.start()
    last = 0.0
    for line in proc.stdout:
        if job_id in _cancelled:
            proc.terminate()
            break
        k, _, v = line.strip().partition("=")
        snap[k] = v.strip()
        if k != "progress":
            continue
        # Fin d'un bloc -progress : instantané cohérent (frame, fps, speed, out_time…).
        try:
            us = int(snap.get("out_time_us") or snap.get("out_time_ms") or 0)
        except ValueError:
            us = 0
        try:
            speed = float((snap.get("speed") or "0").rstrip("x") or 0)
        except ValueError:
            speed = 0.0
        try:
            fps = float(snap.get("fps") or 0)
        except ValueError:
            fps = 0.0
        live.update(out_time_s=us / 1e6, speed=speed, fps=fps, frame=snap.get("frame"),
                    bitrate=snap.get("bitrate"), size=int(snap.get("total_size") or 0)
                    if (snap.get("total_size") or "").isdigit() else None, updated=time.time())
        if total_s > 0 and time.time() - last > 0.5:
            frac = min(1.0, max(0.0, us / 1e6 / total_s))
            _set_job(job_id, progress=p0 + (p1 - p0) * frac)
            last = time.time()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    t_err.join(timeout=2)
    with _procs_lock:
        _running_procs.pop(job_id, None)
    return proc.returncode, stderr_lines


# ─── Planche d'images (base des médias) ───────────────────────────────────────
# Une PLANCHE = n images réparties sur la durée d'un média vidéo, assemblées en une grille JPEG
# (cols × rows cases de w × h, ordre ligne par ligne) : mode « Pellicule » de la bibliothèque et
# survol instantané. Fabriquée à partir du PROXY de lecture (une image clé par seconde) en ne
# décodant QUE les images clés (`-skip_frame nokey`) : les instants sont ceux des images clés, donc
# au plus une case par seconde. Deux chemins, même fonction : à la fin d'un job de proxy de la
# ferme (`params.storyboard`), sur le proxy tout juste écrit ; ou job `storyboard` de la ferme
# (rattrapage d'un proxy existant). La planche est écrite sous `.farm/storyboards/` (copie de
# travail cachée) : l'orchestrateur la rapatrie dans sa propre base puis l'efface (/farm/remove).
SB_MAX_DEFAULT, SB_W_DEFAULT, SB_COLS, SB_QUALITY = 120, 320, 10, 5   # -q:v 5 : JPEG qualité moyenne
SB_DIR = ".farm/storyboards"
FARM_JOB_TYPES = ("storyboard",)   # types réservés à l'orchestrateur (jamais proposés à l'UI)


def _sb_spec(params):
    s = params.get("storyboard")
    s = s if isinstance(s, dict) else {{}}
    try:
        n = max(1, min(400, int(s.get("max") or SB_MAX_DEFAULT)))
        w = max(64, min(640, int(s.get("w") or SB_W_DEFAULT))) // 2 * 2
    except (TypeError, ValueError):
        raise PlanError("planche : max / w invalides")
    return n, w


def _sb_keyframes(path):
    """Instants (s) des images clés de la 1re vidéo, lus sur les PAQUETS (démultiplexage seul)."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "packet=pts_time,flags", "-of", "csv=p=0", path],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                         timeout=900).stdout
    keys = set()
    for ln in out.splitlines():
        t, _, fl = ln.partition(",")
        if "K" in fl:
            try:
                keys.add(round(float(t), 3))
            except ValueError:
                pass
    return sorted(keys)


def _sb_pick(k, n_max):
    """Indices de `n` images clés réparties uniformément parmi `k` (centre de chaque part), n ≤ k."""
    n = min(int(n_max), int(k))
    return [min(k - 1, int((i + 0.5) * k / n)) for i in range(n)] if n > 0 else []


def _sb_select(idx):
    """Expression `select` des indices retenus, en arbre ÉQUILIBRÉ : une somme en chaîne de 120
    termes dépasse la profondeur de l'analyseur d'expressions de ffmpeg (« Cannot allocate memory »,
    mesuré 2026-10-12 avec ffmpeg 7.1)."""
    terms = ["eq(n,%d)" % i for i in idx]
    while len(terms) > 1:
        terms = ["(%s+%s)" % (terms[i], terms[i + 1]) if i + 1 < len(terms) else terms[i]
                 for i in range(0, len(terms), 2)]
    return terms[0]


def _storyboard(job_id, src, params, threads=2):
    """Fabrique la planche de `src` (fichier local ou URL de ferme). → description (contrat de la
    base des médias : n, cols, rows, w, h, times) + path (relatif au volume), size, make_s."""
    t0 = time.time()
    n_max, w = _sb_spec(params)
    v = (_probe(src) or {{}}).get("video") or {{}}
    if not v.get("width") or not v.get("height"):
        raise PlanError("planche : pas de piste vidéo")
    keys = _sb_keyframes(src)
    if not keys:
        raise PlanError("planche : aucune image clé lisible")
    idx = _sb_pick(len(keys), n_max)
    n = len(idx)
    cols = min(SB_COLS, n)
    rows = (n + cols - 1) // cols
    # Pixels carrés (c'est le cas du proxy) : la hauteur suit le rapport, paire.
    h = max(2, int(round(w * float(v["height"]) / float(v["width"]) / 2.0)) * 2)
    rel = "%s/job%d.jpg" % (SB_DIR, job_id)
    dest = os.path.join(os.path.realpath(MEDIA_ROOT), rel)
    # Écrite HORS de .farm/ puis déplacée, le dossier recréé AU DERNIER MOMENT : `/farm/remove`
    # d'une planche précédente efface les dossiers de travail VIDES, et ffmpeg n'ouvre sa sortie
    # qu'après avoir tout décodé (20 s pour 12 min) — `.farm/storyboards` disparaissait entre-temps
    # (« Error muxing a packet : Input/output error », proxy du PGM, 2026-10-12, 3 échecs sur 3).
    fd, tmp = tempfile.mkstemp(prefix="sb%d_" % job_id, suffix=".jpg")
    os.close(fd)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", str(max(1, int(threads))),
           "-skip_frame", "nokey", "-i", src, "-an", "-sn", "-dn",
           "-vf", "select='%s',scale=%d:%d:flags=bilinear,tile=%dx%d" % (_sb_select(idx), w, h, cols, rows),
           "-frames:v", "1", "-q:v", str(SB_QUALITY), tmp]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True)
    with _procs_lock:
        _running_procs[job_id] = proc
    try:
        _, err = proc.communicate(timeout=1800)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()
    finally:
        with _procs_lock:
            _running_procs.pop(job_id, None)
    if job_id in _cancelled or proc.returncode != 0 or not os.path.getsize(tmp):
        _rm(tmp)
        if job_id in _cancelled:
            raise PlanError("planche annulée")
        raise PlanError("planche : ffmpeg rc=%s %s" % (proc.returncode, (err or "").strip()[-300:]))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(tmp, dest)
    return {{"n": n, "cols": cols, "rows": rows, "w": w, "h": h, "times": [keys[i] for i in idx],
            "path": rel, "size": os.path.getsize(dest), "make_s": round(time.time() - t0, 2),
            "keyframes": len(keys)}}


def _storyboard_job(job, params, inp):
    """Job `storyboard` de la ferme : la planche seule, d'un proxy existant."""
    job_id = job["id"]
    _phase[job_id] = "planche"
    sb = _storyboard(job_id, inp, params, _threads_per_job())
    info = {{"notes": [], "storyboard": sb, "result": {{"size": sb["size"], "encode_s": sb["make_s"]}}}}
    _set_job(job_id, info=json.dumps(info), output=sb["path"])
    log("job #%d : planche %d images (%dx%d) en %.1f s, %d octets" % (job_id, sb["n"], sb["cols"], sb["rows"],
                                                                       sb["make_s"], sb["size"]))
    return "done", None


def _process(job):
    job_id = job["id"]
    try:
        params = json.loads(job["params"] or "{{}}")
    except Exception:
        params = {{}}
    # Source DISTANTE (ferme) : lue par ffmpeg en HTTP sur le transcoder du nœud qui la détient.
    remote = _is_farm_url(job["input"])
    inp = job["input"] if remote else _safe(job["input"], allow_ext=True)
    if job["type"] == "storyboard":
        if not remote and not os.path.isfile(inp):
            raise PlanError("source introuvable : %s" % job["input"])
        return _storyboard_job(job, params, inp)
    out = _safe(job["output"])
    if not remote and not os.path.isfile(inp):
        raise PlanError("source introuvable : %s" % job["input"])
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if params.get("_farm_proxy"):
        final = _reserve_output(out, bool(params.get("overwrite")))
    else:
        # La sortie est une VERSION du média source : son identité et la clé de version AVANT le
        # nom (il les porte) ; reprises dans le sidecar de sortie.
        mid, n0 = _media_identity(inp, params)
        key = _version_key(job["type"], params)
        if params.get("as") == "asset":
            # NOUVELLE FICHE, reliée à l'original (`derived_from` dans le sidecar) : sa propre
            # identité, donc son propre code ; la clé du préréglage reste dans le nom
            # (`clip_prores4444__d4e5f6.mov`) pour qu'on distingue les sorties d'un même original.
            new = _derived_id(mid, key)
            params["_media_id"], params["_version"], params["_derived_from"] = new, "original", mid
            d0, b0 = os.path.split(out)
            st0, ext0 = os.path.splitext(_strip_code(b0))
            final = _reserve_coded(os.path.join(d0, "%s_%s%s" % (st0, key, ext0)), new, None, 6)
        else:
            params["_media_id"], params["_version"] = mid, key
            final = _reserve_coded(out, mid, params["_version"], n0)
    # Vérifiée sur le nom FINAL : `out` est la base de la source avant le code et la clé de version
    # (`clip.mp4` pour `clip.mp4`), ce n'est pas le fichier qui sera écrit.
    if os.path.realpath(final) == os.path.realpath(inp):
        _release_output(final)
        raise PlanError("la sortie serait la source elle-même")
    try:
        if final != out:
            _set_job(job_id, output=_rel_media(final))
        return _encode(job, params, inp, final)
    finally:
        _release_output(final)


def _encode(job, params, inp, out):
    job_id = job["id"]

    _phase[job_id] = "analyse"
    usable = _usable_cpus()
    threads = _threads_per_job(usable)
    probe = _probe(inp, detect=(job["type"] == "video"))
    _, t_in, t_out = _seek_args(params)
    total = ((t_out if t_out is not None else (probe["duration"] or 0.0)) - t_in) if probe["duration"] or t_out else 0.0

    # Valider le plan AVANT la mesure de loudness (un preset impossible échoue tout de suite).
    _build(job["type"], inp, out, params, probe)
    gain, loud = 0.0, None
    p0 = 0.0
    if _want_loudness(params) and _channels(probe):
        _phase[job_id] = "loudness"
        seek, _, _ = _seek_args(params)

        def _track(proc):
            with _procs_lock:
                _running_procs[job_id] = proc
        lufs, peak = _measure_loudness(inp, _channels(probe), seek, _track, threads)
        with _procs_lock:
            _running_procs.pop(job_id, None)
        if job_id in _cancelled:
            return "cancelled", None
        notes_l = []
        gain = _loudness_gain(lufs, peak, notes_l)
        loud = {{"measured_lufs": lufs, "true_peak_dbtp": peak, "gain_db": gain,
                "target_lufs": LOUDNESS_TARGET, "notes": notes_l}}
        p0 = 0.15

    # Écriture dans un fichier caché, renommé au succès : une sortie visible est COMPLÈTE.
    tmp = os.path.join(os.path.dirname(out), ".%s.job%d.part%s" % (
        os.path.basename(os.path.splitext(out)[0]), job_id, os.path.splitext(out)[1]))
    cmd, info = _build(job["type"], inp, tmp, params, probe, gain_db=gain)
    cmd = _apply_threads(cmd, threads)
    info["threads"] = {{"per_job": threads, "usable_cpus": usable, "max_concurrent": _limit}}
    if loud:
        info["loudness"] = loud
        info["notes"] = info["notes"] + loud["notes"]
    info["source"] = {{"video": probe.get("video"), "audio": probe.get("audio"), "duration": probe.get("duration")}}
    info["cmd"] = cmd
    _set_job(job_id, info=json.dumps(info))
    log("job #%d : %s → %s | %s | %s" % (job_id, job["input"], _rel_media(out), info.get("video", "-"),
                                          info.get("audio", "-")))
    log("job #%d cmd : %s" % (job_id, " ".join(cmd)), "debug")
    _phase[job_id] = "encodage"
    t0 = time.time()
    rc, err = _run_ffmpeg(job_id, cmd, total, p0, 1.0)
    lines = [l for l in err if l.strip() and "Guessed Channel Layout" not in l]
    if job_id in _cancelled:
        _rm(tmp)
        return "cancelled", None
    if rc != 0:
        _rm(tmp)
        info["log_tail"] = lines[-30:]
        _set_job(job_id, info=json.dumps(info))
        return "failed", "\n".join(lines[-10:]) or "ffmpeg rc=%d" % rc
    os.replace(tmp, out)
    took = time.time() - t0
    info["result"] = {{"size": os.path.getsize(out), "encode_s": round(took, 1),
                      "realtime_factor": round(total / took, 2) if took > 0 and total else None}}
    _set_job(job_id, info=json.dumps(info))
    if params.get("_farm_proxy") and params.get("storyboard"):
        # Planche d'images à partir du proxy TOUT JUSTE écrit (images clés seules) : un échec ici
        # ne coûte pas le proxy — il est dit (`storyboard_error`), la base relance une planche seule.
        _phase[job_id] = "planche"
        try:
            info["storyboard"] = _storyboard(job_id, out, params, threads)
        except Exception as e:
            info["storyboard_error"] = str(e)
            log("job #%d : planche non faite : %s" % (job_id, e), "warning")
        _set_job(job_id, info=json.dumps(info))
    try:
        # Proxy de lecture : une INSTANCE du média source, pas un nouveau média — pas de sidecar
        # (la base des médias l'enregistre elle-même, sous le média qu'il sert).
        if not params.get("_farm_proxy"):
            _write_output_sidecar(job, params, inp, out, info)
    except Exception as e:                                       # la sortie reste bonne sans lui
        log("job #%d : sidecar de sortie non écrit : %s" % (job_id, e), "warning")
    # Watchfolder « supprimer la source » : jamais sur un dossier réseau (lecture seule), et
    # seulement après un succès. Avant 0.6.0 l'option était enregistrée mais jamais appliquée.
    if params.get("_wf_delete_input") and not _is_ext(job["input"]):
        try:
            os.remove(inp)
            log("job #%d : source supprimée (watchfolder) %s" % (job_id, job["input"]))
        except OSError as e:
            log("job #%d : suppression de la source impossible : %s" % (job_id, e), "warning")
    return "done", None


# ─── Sidecar de sortie : tout ce que le travail sait, pour la BASE DES MÉDIAS ─────────────────
# Une sortie du transcodeur est une source parfaite de métadonnées : préréglage, plan réellement
# appliqué, loudness mesurée, écarts à la demande, durées, commande, versions, qui l'a demandée…
# Le sidecar `<sortie>.xml` les porte (bloc <transcode> en JSON), avec l'identité du média SOURCE
# et la clé de VERSION de la sortie : la base la range d'elle-même sous la fiche de la source, comme
# une version de plus. Même schéma <media> que le recorder.
_ffmpeg_version = None
_ID_RE = re.compile(r'<media\b[^>]*?\bid="([^"]+)"')


def _ffmpeg_ver():
    global _ffmpeg_version
    if _ffmpeg_version is None:
        try:
            first = subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=10).stdout.decode().splitlines()[0]
            _ffmpeg_version = first.replace("ffmpeg version ", "").split(" Copyright")[0]
        except Exception:
            _ffmpeg_version = ""
    return _ffmpeg_version


def _source_media_id(inp, params):
    origin = params.get("_origin") or {{}}
    if origin.get("asset_id"):
        return origin["asset_id"]
    try:
        with open(inp + ".xml", "r", encoding="utf-8", errors="replace") as f:
            m = _ID_RE.search(f.read(65536))
        return m.group(1) if m else ""
    except OSError:
        return ""


def _fingerprint(path):
    """Empreinte du contenu, MÊME méthode que la base des médias (script_templates/media_scan.py) :
    blake2b-128 de (taille, 4 premiers Mo, 4 derniers Mo). Elle permet à la base de retrouver la
    source d'une sortie quand l'entrée est arrivée sans sidecar (dossier de dépôt)."""
    chunk = 4 << 20
    size = os.path.getsize(path)
    h = hashlib.blake2b(digest_size=16)
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(chunk))
        if size > chunk:
            f.seek(max(chunk, size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()


def _write_output_sidecar(job, params, inp, out, info):
    import uuid as _uuid
    import xml.sax.saxutils as _sx
    esc = _sx.escape
    j = _db_rows("SELECT * FROM jobs WHERE id=?", (job["id"],))
    row = j[0] if j else {{}}
    meta = _output_meta()
    meta.update(_parse_meta(params.get("meta") or {{}}))
    origin = params.get("_origin") or {{}}
    preset = params.get("preset") or params.get("audio_preset") or ""
    try:
        _src_st = os.stat(inp)
        _src_fp = _fingerprint(inp)
    except OSError:
        _src_st, _src_fp = None, ""
    # Source DISTANTE (ferme) : elle n'est pas sur ce disque — l'orchestrateur a relevé son
    # identité sur le nœud qui la détient (chemin, empreinte, taille, date).
    _fs = params.get("_farm_src") or {{}}
    proc = {{
        "job_id": job["id"], "operation": job["type"], "preset": preset,
        "version": params.get("_version") or "", "version_label": _version_label(job["type"], params),
        "params": {{k: v for k, v in params.items() if not k.startswith("_") and k != "meta"}},
        "source": {{"path": _fs.get("path") or job["input"], "asset_id": _source_media_id(inp, params),
                    "fingerprint": _src_fp or _fs.get("fingerprint") or "",
                    "size": _src_st.st_size if _src_st else _fs.get("size"),
                    "mtime": datetime.datetime.fromtimestamp(_src_st.st_mtime).isoformat(timespec="seconds") if _src_st else _fs.get("mtime"),
                    **(info.get("source") or {{}})}},
        "plan": {{"video": info.get("video"), "audio": info.get("audio")}},
        "notes": info.get("notes") or [], "loudness": info.get("loudness"),
        "threads": info.get("threads"), "result": info.get("result"),
        "cmd": " ".join(str(x) for x in (info.get("cmd") or [])),
        "ffmpeg": _ffmpeg_ver(), "transcoder": {{"hostname": HOSTNAME, "version": PLUGIN_VERSION}},
        "submitted_by": origin.get("user") or "", "watchfolder": params.get("_wf"),
        "farm": {{"job": params["_farm_job"], "node": _fs.get("node")}} if params.get("_farm_job") else None,
        "created_at": row.get("created_at"), "started_at": row.get("started_at"), "completed_at": _now(),
        "meta": meta,
    }}
    probe = _probe(out)
    v = (probe.get("video") or {{}}) if isinstance(probe.get("video"), dict) else {{}}
    dur = probe.get("duration") or 0
    blob = json.dumps(proc, ensure_ascii=False).replace("]]>", "]]]]><![CDATA[>")
    # Identité = celle du média SOURCE, `version` = la clé de cette sortie : la base la range sous
    # la fiche de la source. `as: asset` : identité PROPRE + `derived_from` = la source — la base en
    # fait une fiche à part, reliée à son original.
    der = params.get("_derived_from") or ""
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<media id="%s" version="%s" origin="transcoder"%s>\n'
           '  <file>%s</file>\n  <container>%s</container>\n  <created_at>%s</created_at>\n'
           '  <duration>%.3f</duration>\n  <status>closed</status>\n  <profile>%s</profile>\n'
           '%s'
           '  <transcode><![CDATA[%s]]></transcode>\n'
           '</media>\n') % (
        esc(params.get("_media_id") or str(_uuid.uuid4())), esc(params.get("_version") or "original"),
        (' derived_from="%s"' % esc(der)) if der else "",
        esc(os.path.basename(out)), esc(HOSTNAME), esc(_now()),
        float(dur), esc(str(preset)),
        ('  <format width="%s" height="%s" codec="%s"/>\n' % (v.get("width") or "", v.get("height") or "", esc(str(v.get("codec") or ""))))
        if v.get("width") else "",
        blob)
    tmp = out + ".xml.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(xml)
    os.replace(tmp, out + ".xml")


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _job_worker():
    while True:
        time.sleep(1)
        try:
            job = _claim_job()
        except Exception as e:
            log("file de jobs illisible : %s" % e, "error")
            continue
        if job is None:
            continue
        job_id = job["id"]
        try:
            status, err = _process(job)
        except PlanError as e:
            status, err = "failed", str(e)
        except Exception as e:
            # Un job ne doit JAMAIS tuer son worker : avant 0.6.0 un chemin invalide levait
            # hors de tout try, le thread mourait et le job restait « running » pour toujours.
            status, err = "failed", "%s: %s" % (type(e).__name__, e)
        _phase.pop(job_id, None)
        _live.pop(job_id, None)
        with _claim_lock:
            _active.discard(job_id)
        if job_id in _cancelled:
            status, err = "cancelled", None
            _cancelled.discard(job_id)
        cols = {{"status": status, "completed_at": _now()}}
        if status == "done":
            cols["progress"] = 1
        if err:
            cols["error"] = err
        try:
            _set_job(job_id, **cols)
        except Exception as e:
            log("job #%d : statut final non écrit : %s" % (job_id, e), "error")
        log("job #%d %s%s" % (job_id, status, (" : " + err.splitlines()[-1]) if err else ""),
            "info" if status != "failed" else "warning")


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
            json.dump(sorted(seen), f)
    except Exception:
        pass


def _wf_scan_one(wf, prev_sizes):
    wf_id = wf["id"]
    input_dir = _safe(wf["input_dir"], allow_ext=True)
    out_dir = wf["output_dir"]
    op = wf["operation"]
    try:
        params = json.loads(wf["params"] or "{{}}")
    except Exception:
        params = {{}}
    delete_inp = bool(wf["delete_input"]) and not _is_ext(wf["input_dir"])
    seen = _wf_load_seen(wf_id)
    files = [f for f in os.listdir(input_dir)
             if os.path.isfile(os.path.join(input_dir, f))
             and f.lower().endswith(MEDIA_EXTS)
             and not f.startswith(".")]
    for fn in files:
        fp = os.path.join(input_dir, fn)
        try:
            st = os.stat(fp)
        except OSError:
            continue
        # Identité = nom + taille + date : un fichier REMPLACÉ sous le même nom est retraité.
        # (Les entrées d'avant 0.6.0 ne portent que le nom — toujours reconnues.)
        ident = "%s|%d|%d" % (fn, st.st_size, int(st.st_mtime))
        if ident in seen or fn in seen:
            continue
        key = "%d:%s" % (wf_id, fn)
        prev = prev_sizes.get(key)
        prev_sizes[key] = st.st_size
        if prev is None or prev != st.st_size:
            continue  # pas encore stable
        base, _ = os.path.splitext(_strip_code(fn))         # le code d'une source déposée ne se cumule pas
        out_rel = os.path.join(out_dir, base + _output_ext(op, params))
        in_rel = fp if _is_ext(wf["input_dir"]) else os.path.join(wf["input_dir"], fn)
        p = dict(params)
        # D'où arrive le fichier : le dossier de dépôt (nom, dossiers d'entrée et de sortie) et le
        # fichier tel qu'il a été déposé — même sans filiation, une sortie dit d'où elle vient.
        p["_wf"] = {{"id": wf_id, "name": wf["name"] or wf["input_dir"], "input_dir": wf["input_dir"],
                    "output_dir": wf["output_dir"], "file": fn, "size": st.st_size,
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                    "detected_at": _now()}}
        if delete_inp:
            p["_wf_delete_input"] = True
        try:
            prio = _parse_priority(params.get("priority"))
        except PlanError:
            prio = 0
        _db_exec("INSERT INTO jobs(type,input,output,params,priority,created_at) VALUES(?,?,?,?,?,?)",
                 (op, in_rel, out_rel, json.dumps(p), prio, _now()))
        log("watchfolder #%d : nouveau fichier %s → job" % (wf_id, fn))
        seen.add(ident)
        _wf_save_seen(wf_id, seen)
        prev_sizes.pop(key, None)
    _db_exec("UPDATE watchfolders SET last_scan=? WHERE id=?", (_now(), wf_id))


def _wf_scanner():
    prev_sizes = {{}}
    errors = {{}}
    while True:
        time.sleep(10)
        try:
            wfs = _db_rows("SELECT * FROM watchfolders WHERE enabled=1")
        except Exception:
            continue
        for wf in wfs:
            try:
                _wf_scan_one(wf, prev_sizes)
                if errors.pop(wf["id"], None):
                    log("watchfolder #%d : de nouveau lisible" % wf["id"])
            except Exception as e:
                # Un dossier absent (partage démonté…) ne doit ni tuer le scanner ni noyer le
                # journal : une ligne au changement d'état.
                msg = "%s: %s" % (type(e).__name__, e)
                if errors.get(wf["id"]) != msg:
                    log("watchfolder #%d : %s" % (wf["id"], msg), "warning")
                errors[wf["id"]] = msg


# ─── HTTP servers ─────────────────────────────────────────────────────────────
def _counts():
    try:
        rows = _db_rows("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        c = {{r["status"]: r["n"] for r in rows}}
        wf_active = _db_rows("SELECT COUNT(*) AS n FROM watchfolders WHERE enabled=1")[0]["n"]
        last = _db_rows("SELECT id, status, output, error FROM jobs "
                        "WHERE status IN ('done','failed','cancelled') ORDER BY completed_at DESC, id DESC LIMIT 1")
    except Exception:
        c, wf_active, last = {{}}, 0, []
    last = last[0] if last else {{}}
    return {{"jobs_running": c.get("running", 0), "jobs_pending": c.get("pending", 0),
            "jobs_failed": c.get("failed", 0), "jobs_done": c.get("done", 0),
            "jobs_cancelled": c.get("cancelled", 0),
            "max_concurrent": _limit, "pool_max": POOL_MAX, "cpu_count": os.cpu_count(),
            "usable_cpus": _usable_cpus(), "threads_per_job": _threads_per_job(),
            "watchfolders_active": wf_active,
            "last_job_id": last.get("id"), "last_job_status": last.get("status"),
            "last_job_output": last.get("output")}}


_FINISHED = ("done", "failed", "cancelled")
_STATUS_GROUPS = {{"active": ("running", "pending"), "finished": _FINISHED}}
# Ordre de la file : en cours, puis en attente DANS L'ORDRE OÙ ELLE SERA SERVIE (priorité puis
# arrivée), puis terminés du plus récent au plus ancien.
_QUEUE_ORDER = ("CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, "
                "CASE WHEN status='pending' THEN -priority ELSE 0 END, "
                "CASE WHEN status='pending' THEN id ELSE -id END")


def _decode_job(j):
    for k in ("params", "info"):
        try:
            j[k] = json.loads(j[k] or "{{}}")
        except Exception:
            j[k] = {{}}
    j["phase"] = _phase.get(j["id"])
    lv = _live.get(j["id"])
    if lv:
        eta = None
        if lv.get("speed") and lv.get("total_s"):
            eta = max(0.0, (lv["total_s"] - lv.get("out_time_s", 0)) / lv["speed"])
        j["live"] = {{"fps": lv.get("fps"), "speed": lv.get("speed"), "frame": lv.get("frame"),
                     "bitrate": lv.get("bitrate"), "size": lv.get("size"),
                     "out_time_s": lv.get("out_time_s"), "total_s": lv.get("total_s"),
                     "eta_s": round(eta) if eta is not None else None}}
    return j


def _queue_positions():
    rows = _db_rows("SELECT id FROM jobs WHERE status='pending' ORDER BY priority DESC, id")
    return {{r["id"]: i + 1 for i, r in enumerate(rows)}}


def _list_jobs(qs):
    """GET /jobs : filtre par statut (liste, ou « active » / « finished »), type, texte (nom
    d'entrée ou de sortie) ; pagination. Les COMPTES par statut portent sur toute la file."""
    def arg(k, d=""):
        return ((qs.get(k) or [d])[0] or d).strip()
    where, args = [], []
    st = arg("status")
    if st:
        sts = []
        for x in st.split(","):
            sts += list(_STATUS_GROUPS.get(x, (x,)))
        where.append("status IN (%s)" % ",".join("?" * len(sts)))
        args += sts
    ty = arg("type")
    if ty:
        where.append("type=?")
        args.append(ty)
    q = arg("q")
    if q:
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(input LIKE ? ESCAPE '\\' OR output LIKE ? ESCAPE '\\')")
        args += [like, like]
    try:
        limit = max(1, min(1000, int(arg("limit", "200"))))
        offset = max(0, int(arg("offset", "0")))
    except ValueError:
        limit, offset = 200, 0
    w = (" WHERE " + " AND ".join(where)) if where else ""
    total = _db_rows("SELECT COUNT(*) AS n FROM jobs" + w, tuple(args))[0]["n"]
    jobs = _db_rows("SELECT * FROM jobs%s ORDER BY %s LIMIT ? OFFSET ?" % (w, _QUEUE_ORDER),
                    tuple(args) + (limit, offset))
    pos = _queue_positions()
    for j in jobs:
        _decode_job(j)
        j["queue_pos"] = pos.get(j["id"])
        j.get("info", {{}}).pop("cmd", None)      # le détail (/job) la porte ; la liste reste légère
        j.get("info", {{}}).pop("log_tail", None)
    counts = {{r["status"]: r["n"] for r in _db_rows("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}}
    usable = _usable_cpus()
    return {{"jobs": jobs, "total": total, "counts": counts, "max_concurrent": _limit, "pool_max": POOL_MAX,
            "usable_cpus": usable, "threads_per_job": _threads_per_job(usable),
            "priorities": PRIORITIES}}


def _job_detail(job_id):
    rows = _db_rows("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not rows:
        return None
    j = _decode_job(rows[0])
    j["queue_pos"] = _queue_positions().get(job_id)
    lv = _live.get(job_id)
    if lv and lv.get("log") is not None:
        j["log_tail"] = [l for l in list(lv["log"]) if l.strip() and "Guessed Channel Layout" not in l][-15:]
    return j


def _presets_payload():
    video = [{{"id": k, "label": p["label"], "family": p["family"], "ext": p["ext"],
              "version": _version_key("video", {{"preset": k}}),
              "interlace": p["interlace"], "audio": p["audio"], "layout": p["layout"],
              "sizes": ["%dx%d" % s for s in p.get("sizes") or []]}}
             for k, p in VIDEO_PRESETS.items()]
    audio = [{{"id": k, "label": p["label"], "ext": p["ext"], "lossless": p["lossless"],
              "version": _version_key("audio", {{"audio_preset": k}})}}
             for k, p in AUDIO_PRESETS.items()]
    return {{"video": video, "audio": audio, "cadences": CADENCES, "audio_layouts": list(AUDIO_LAYOUTS),
            "loudness": {{"target_lufs": LOUDNESS_TARGET, "true_peak_dbtp": TRUE_PEAK_MAX}},
            # Liste plate pour les options de macro (`options_path: "all"`).
            "all": [{{"id": v["id"], "label": v["label"]}} for v in video]
                   + [{{"id": a["id"], "label": a["label"]}} for a in audio]}}


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = {{"plugin_version": PLUGIN_VERSION, "running": True}}
        payload.update(_counts())
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a): pass


_SUBMIT_KEYS = ("priority", "preset", "audio_preset", "cadence", "fps", "width", "height", "audio", "loudness",
                "in_point", "out_point", "src_scan", "output_dir", "overwrite", "version",
                "text", "bg_color", "fg_color", "font_size")


def _submit(body, trusted=False):
    """Crée un job. Accepte la forme de l'UI ({{type, input, params:{{…}}}}) ET la forme PLATE des
    macros (les paramètres d'action arrivent au premier niveau du corps). → (code, réponse).
    `trusted` (orchestrateur authentifié) : seul à pouvoir poser une source DISTANTE (URL de
    ferme) et les champs `_farm_*`."""
    job_type = (body.get("type") or body.get("operation") or "").strip()
    inp = (body.get("input") or "").strip()
    out = (body.get("output") or "").strip()
    params = dict(body.get("params") or {{}})
    for k in _SUBMIT_KEYS:
        if k in body and body[k] not in (None, "") and k not in params:
            params[k] = body[k]
    if job_type not in JOB_TYPES and not (trusted and job_type in FARM_JOB_TYPES):
        return 400, {{"ok": False, "error": "type invalide (%s)" % ", ".join(JOB_TYPES)}}
    if not trusted:
        for k in [k for k in params if k.startswith("_farm")]:
            params.pop(k)
    remote = _is_farm_url(inp)
    if remote and not trusted:
        return 403, {{"ok": False, "error": "source distante réservée à la ferme"}}
    # L'action de macro n'a qu'UN champ « preset » (liste commune) : un preset audio y est
    # rangé sous ce nom pour une opération audio.
    if job_type in ("audio", "extract") and params.get("preset") in AUDIO_PRESETS and not params.get("audio_preset"):
        params["audio_preset"] = params.pop("preset")
    if not inp:
        return 400, {{"ok": False, "error": "input manquant"}}
    try:
        full = inp if remote else _safe(inp, allow_ext=True)
        if out:
            _safe(out)
    except ValueError:
        return 403, {{"ok": False, "error": "chemin invalide"}}
    if not remote and not os.path.isfile(full):
        return 404, {{"ok": False, "error": "source introuvable : %s" % inp}}
    # Erreurs de paramètres refusées À LA SOUMISSION (preset inconnu, cadence illisible,
    # points incohérents) plutôt qu'en file d'attente.
    try:
        prio = _parse_priority(params.pop("priority", None))
        if job_type == "storyboard":
            _sb_spec(params)
        else:
            p = _resolve_presets(job_type, params)
            _version_key(job_type, p)
            _seek_args(p)
            _audio_spec(job_type, p)
            if job_type == "video":
                _parse_cadence(p, False)
    except PlanError as e:
        return 400, {{"ok": False, "error": str(e)}}
    if job_type == "storyboard":
        out = SB_DIR + "/pending.jpg"    # réel : `.farm/storyboards/job<n>.jpg`, posé à la fin du job
    if not out:
        # Base de la SOURCE sans son code de média : la sortie, VERSION du même média, reprend ce
        # code avec la clé de version (cf. _reserve_coded) — `clip__a1b2c3.mov` → `clip__a1b2c3_h264.mp4`.
        base, _ = os.path.splitext(_strip_code(os.path.basename(params.get("_farm_src_name") or inp)))
        out = os.path.join(params.get("output_dir") or "", base + _output_ext(job_type, params))
    job_id = _db_exec("INSERT INTO jobs(type,input,output,params,priority,created_at) VALUES(?,?,?,?,?,?)",
                      (job_type, inp, out, json.dumps(params), prio, _now()))
    log("job #%d soumis : %s %s" % (job_id, job_type, inp))
    return 200, {{"ok": True, "id": job_id, "output": out}}


# ─── Ferme de transcodage ─────────────────────────────────────────────────────
# La FILE de la ferme vit dans l'orchestrateur (app/transcode_farm.py) : il pousse un job ici
# quand ce conteneur a une place libre. Ce qui suit ne sert qu'à DÉPLACER les fichiers entre
# nœuds, les volumes /mnt/media étant locaux à chaque nœud :
#   - servir un fichier local à un transcoder d'un autre nœud, qui le LIT à distance (ffmpeg
#     lit en HTTP avec Range : aucune copie) — /farm/share + GET /farm/file/<jeton> ;
#   - recevoir une source copiée par l'hôte d'un autre nœud (curl -T) — /farm/receive + PUT ;
#   - rapatrier une sortie produite ailleurs — /farm/fetch ;
#   - effacer les copies de travail, sous .farm/ seulement — /farm/remove.
# Gestion réservée à l'orchestrateur : en-tête X-MXL-Agent-Token = MXL_AGENT_TOKEN du conteneur.
# Sans jeton (conteneur d'avant l'injection), la ferme est REFUSÉE plutôt qu'ouverte : ces
# routes donnent accès au CONTENU des fichiers. Le jeton d'un fichier servi, lui, est une URL de
# capacité (128 bits) : ffmpeg ne sait pas joindre un en-tête à chaque requête Range.
FARM_DIR = ".farm"
_FARM_TOKEN_RE = re.compile(r"^[0-9a-f]{{32}}$")
_FARM_URL_RE = re.compile(r"^http://[0-9]{{1,3}}(?:\.[0-9]{{1,3}}){{3}}:[0-9]{{2,5}}/farm/file/[0-9a-f]{{32}}$")
_farm_lock = threading.Lock()
_farm_shares = {{}}     # jeton → {{path (absolu), expires}}
_farm_uploads = {{}}    # jeton → {{dest, expires, state, path, size, error}}
_farm_fetches = {{}}    # jeton → {{url, dest, state, path, size, error}}
FARM_TTL_MAX = 7 * 24 * 3600


def _farm_authorized(headers):
    tok = os.environ.get("MXL_AGENT_TOKEN") or ""
    return bool(tok) and hmac.compare_digest(headers.get("X-MXL-Agent-Token") or "", tok)


def _farm_rate(body):
    """Plafond de débit (octets/s) d'un transfert, fixé par l'orchestrateur (réglage
    `media_copy_rate_mbps`, comme les copies de la base des médias) : ces transferts passent par le
    réseau qui porte aussi le pilotage. None = sans plafond."""
    try:
        r = int(body.get("rate") or 0)
        return r if r > 0 else None
    except (TypeError, ValueError):
        return None


def _throttle(sent, t0, rate):
    if rate:
        ahead = sent / float(rate) - (time.time() - t0)
        if ahead > 0:
            time.sleep(min(ahead, 1.0))


def _farm_ttl(body):
    try:
        return max(60, min(FARM_TTL_MAX, int(body.get("ttl_s") or 24 * 3600)))
    except (TypeError, ValueError):
        return 24 * 3600


def _farm_token(body):
    tok = str(body.get("token") or "")
    if not _FARM_TOKEN_RE.match(tok):
        raise PlanError("jeton invalide")
    return tok


def _farm_purge_expired():
    now = time.time()
    with _farm_lock:
        for reg in (_farm_shares, _farm_uploads):
            for k in [k for k, v in reg.items() if v["expires"] < now]:
                reg.pop(k, None)


def _farm_safe_dest(rel):
    """Destination d'une copie : sous MEDIA_ROOT, jamais un chemin réseau."""
    if not rel or _is_ext(rel):
        raise PlanError("destination invalide")
    return _safe(rel)


def _is_farm_url(s):
    return bool(_FARM_URL_RE.match(s or ""))


def _farm_remove(rel):
    """Efface une copie de travail. Seulement sous .farm/ : une sortie livrée ou une source de
    l'exploitant ne s'effacent pas par ce chemin."""
    target = _safe(rel)
    root = os.path.realpath(os.path.join(MEDIA_ROOT, FARM_DIR))
    if not target.startswith(root + os.sep):
        raise PlanError("seules les copies de travail (.farm/) s'effacent ainsi")
    if os.path.isfile(target):
        os.remove(target)
    # Dossiers de travail vidés : remonter jusqu'à .farm/ exclu.
    d = os.path.dirname(target)
    while d.startswith(root + os.sep):
        try:
            os.rmdir(d)
        except OSError:
            break
        d = os.path.dirname(d)
    return True


def _farm_receive_body(rfile, length, dest_abs):
    """Écrit `length` octets dans un fichier caché, renommé au succès (jamais d'écrasement)."""
    os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
    final = _reserve_output(dest_abs, False)
    tmp = os.path.join(os.path.dirname(final), "." + os.path.basename(final) + ".part")
    got = 0
    try:
        with open(tmp, "wb") as f:
            while got < length:
                chunk = rfile.read(min(1 << 20, length - got))
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        if got != length:
            raise OSError("transfert interrompu (%d / %d octets)" % (got, length))
        os.replace(tmp, final)
        return final, got
    except Exception:
        _rm(tmp)
        raise
    finally:
        _release_output(final)


def _farm_fetch_worker(token):
    import urllib.request
    with _farm_lock:
        f = _farm_fetches[token]
    final = tmp = None
    try:
        dest = _farm_safe_dest(f["dest"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Le sidecar d'abord : il dit quelle VERSION de quel média arrive. Le fichier de cette même
        # version déjà là (job refait à l'identique) est REMPLACÉ ; tout autre fichier sous ce nom
        # est gardé (« _1 »…).
        side = None
        if f.get("sidecar_url"):
            try:
                with urllib.request.urlopen(f["sidecar_url"], timeout=60) as r:
                    side = r.read(8 << 20)
            except Exception as e:
                log("ferme : sidecar non lu (%s) : %s" % (f["dest"], e), "warning")
        ident = None
        if side:
            txt = side.decode("utf-8", "replace")
            mi, mv = _ID_RE.search(txt), _VERSION_ATTR_RE.search(txt)
            ident = (mi.group(1), mv.group(1) if mv else "original") if mi else None
        final = _reserve_output(dest, bool(ident) and os.path.exists(dest) and _sidecar_ident(dest) == ident)
        tmp = os.path.join(os.path.dirname(final), "." + os.path.basename(final) + ".part")
        got, t0 = 0, time.time()
        with urllib.request.urlopen(f["url"], timeout=60) as r, open(tmp, "wb") as out:
            want = int(r.headers.get("Content-Length") or -1)
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                f["size"] = got
                _throttle(got, t0, f.get("rate"))
        if want >= 0 and got != want:
            raise OSError("transfert interrompu (%d / %d octets)" % (got, want))
        os.replace(tmp, final)
        # Le sidecar suit son média, sous le nom FINAL (une sortie renommée « _1 » garde le sien).
        f["sidecar"] = False
        if side:
            try:
                with open(final + ".xml.tmp", "wb") as out:
                    out.write(side)
                os.replace(final + ".xml.tmp", final + ".xml")
                f["sidecar"] = True
            except Exception as e:
                _rm(final + ".xml.tmp")
                log("ferme : sidecar non rapatrié (%s) : %s" % (_rel_media(final), e), "warning")
        f.update(state="done", path=_rel_media(final), size=got)
        log("ferme : sortie rapatriée → %s (%d octets)" % (_rel_media(final), got))
    except Exception as e:
        if tmp:
            _rm(tmp)
        f.update(state="failed", error="%s: %s" % (type(e).__name__, e))
        log("ferme : rapatriement échoué (%s) : %s" % (f["dest"], e), "error")
    finally:
        if final:
            _release_output(final)


def _farm_serve(handler, token, head=False):
    """GET/HEAD /farm/file/<jeton> : le fichier partagé, avec Range (ffmpeg y saute, un MOV
    dont l'index est en fin de fichier l'exige)."""
    _farm_purge_expired()
    with _farm_lock:
        sh = _farm_shares.get(token)
    if not sh or not os.path.isfile(sh["path"]):
        handler._reply(404, {{"error": "jeton inconnu ou expiré"}}); return
    size = os.path.getsize(sh["path"])
    start, end = 0, size - 1
    rng = handler.headers.get("Range") or ""
    m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
    partial = bool(m and (m.group(1) or m.group(2)))
    if partial:
        if m.group(1):
            start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
        else:
            start = max(0, size - int(m.group(2)))
        if start >= size or start > end:
            handler.send_response(416)
            handler.send_header("Content-Range", "bytes */%d" % size)
            handler.end_headers(); return
    length = end - start + 1 if size else 0
    handler.send_response(206 if partial else 200)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(length))
    if partial:
        handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
    handler.end_headers()
    if head or not length:
        return
    try:
        with open(sh["path"], "rb") as f:
            f.seek(start)
            left, sent, t0 = length, 0, time.time()
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                left -= len(chunk)
                sent += len(chunk)
                _throttle(sent, t0, sh.get("rate"))
    except (BrokenPipeError, ConnectionResetError):
        pass    # le lecteur a fermé (ffmpeg saute ailleurs) : normal


def _farm_post(path, body):
    """Routes de gestion de la ferme (déjà authentifiées). → (code, réponse)."""
    _farm_purge_expired()
    if path == "/farm/share":
        tok = _farm_token(body)
        full = _safe(body.get("path") or "", allow_ext=True)
        if not os.path.isfile(full):
            return 404, {{"error": "fichier introuvable"}}
        with _farm_lock:
            _farm_shares[tok] = {{"path": full, "expires": time.time() + _farm_ttl(body),
                                 "rate": _farm_rate(body)}}
        return 200, {{"ok": True, "size": os.path.getsize(full)}}
    if path == "/farm/unshare":
        with _farm_lock:
            _farm_shares.pop(_farm_token(body), None)
        return 200, {{"ok": True}}
    if path == "/farm/receive":
        tok = _farm_token(body)
        _farm_safe_dest(body.get("dest") or "")
        with _farm_lock:
            _farm_uploads[tok] = {{"dest": body["dest"], "expires": time.time() + _farm_ttl(body),
                                   "state": "waiting", "path": None, "size": 0, "error": None}}
        return 200, {{"ok": True}}
    if path == "/farm/fetch":
        tok = _farm_token(body)
        url = str(body.get("url") or "")
        side = str(body.get("sidecar_url") or "")
        if not _is_farm_url(url) or (side and not _is_farm_url(side)):
            return 400, {{"error": "url de ferme invalide"}}
        _farm_safe_dest(body.get("dest") or "")
        with _farm_lock:
            if tok in _farm_fetches and _farm_fetches[tok]["state"] == "running":
                return 200, {{"ok": True, "state": "running"}}
            _farm_fetches[tok] = {{"url": url, "sidecar_url": side or None, "dest": body["dest"],
                                   "rate": _farm_rate(body),
                                   "state": "running", "path": None, "size": 0, "error": None}}
        threading.Thread(target=_farm_fetch_worker, args=(tok,), daemon=True).start()
        return 200, {{"ok": True, "state": "running"}}
    if path == "/farm/remove":
        _farm_remove(body.get("path") or "")
        return 200, {{"ok": True}}
    return 404, {{"error": "not found"}}


def _farm_get(path, qs):
    tok = (qs.get("token") or [""])[0]
    reg = _farm_uploads if path == "/farm/receive" else _farm_fetches
    with _farm_lock:
        st = dict(reg.get(tok) or {{}})
    if not st:
        return 404, {{"error": "jeton inconnu"}}
    st.pop("expires", None)
    return 200, st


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

        if path.startswith("/farm/file/"):
            _farm_serve(self, path[len("/farm/file/"):]); return
        if path.startswith("/farm/"):
            if not _farm_authorized(self.headers):
                self._reply(403, {{"error": "ferme : jeton d'orchestrateur requis"}}); return
            code, resp = _farm_get(path, qs)
            self._reply(code, resp); return

        if path == "/state":
            st = {{"plugin_version": PLUGIN_VERSION, "media_root": MEDIA_ROOT,
                  "farm_capable": bool(os.environ.get("MXL_AGENT_TOKEN")),
                  "storyboard": True,   # sait faire la planche d'images (job `storyboard`, ≥ 0.11.0)
                  "ext_available": os.path.isdir(EXT_ROOT),
                  "log_level": LOG_LEVEL}}   # lisible en condition de macro
            st.update(_counts())
            self._reply(200, st)

        elif path == "/meta":
            self._reply(200, {{"ok": True, "meta": _output_meta()}})

        elif path == "/presets":
            self._reply(200, _presets_payload())

        elif path == "/jobs":
            self._reply(200, _list_jobs(qs))

        elif path == "/job":
            try:
                job_id = int((qs.get("id") or ["0"])[0])
            except ValueError:
                self._reply(400, {{"error": "id invalide"}}); return
            j = _job_detail(job_id)
            self._reply(200 if j else 404, j or {{"error": "job introuvable"}})

        elif path == "/watchfolders":
            wfs = _db_rows("SELECT * FROM watchfolders ORDER BY id")
            for w in wfs:
                try: w["params"] = json.loads(w["params"] or "{{}}")
                except Exception: w["params"] = {{}}
            self._reply(200, {{"watchfolders": wfs}})

        elif path == "/probe":
            rel = (qs.get("path") or [""])[0]
            try:
                full = _safe(rel, allow_ext=True)
                if not os.path.isfile(full):
                    self._reply(404, {{"error": "fichier introuvable"}}); return
                self._reply(200, _probe(full, detect=(qs.get("detect") or ["0"])[0] in ("1", "true")))
            except ValueError as e:
                self._reply(403, {{"error": str(e)}})
            except Exception as e:
                self._reply(422, {{"error": "analyse impossible : %s" % e}})

        elif path == "/browse":
            rel = (qs.get("path") or [""])[0]
            root = (qs.get("root") or ["media"])[0]
            try:
                if root == "ext":
                    if not os.path.isdir(EXT_ROOT):
                        self._reply(404, {{"error": "aucun dossier réseau accordé à ce projet"}}); return
                    rel_abs = EXT_ROOT + ("/" + rel.strip("/") if rel.strip("/") else "")
                    target = _safe(rel_abs, allow_ext=True)
                else:
                    target = _safe(rel)
                if not os.path.isdir(target):
                    self._reply(400, {{"error": "pas un dossier"}}); return
                items = []
                for name in sorted(os.listdir(target)):
                    if name.startswith("."):
                        continue    # base des jobs, suivi des watchfolders, sorties en cours
                    full = os.path.join(target, name)
                    try:
                        st = os.stat(full)
                        items.append({{
                            "name": name,
                            "type": "dir" if os.path.isdir(full) else "file",
                            "size": st.st_size,
                            "mtime": int(st.st_mtime),
                            "ext": os.path.splitext(name)[1].lower(),
                        }})
                    except OSError:
                        pass
                items.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
                self._reply(200, {{"path": rel, "root": root, "items": items,
                                  "ext_available": os.path.isdir(EXT_ROOT)}})
            except ValueError as e:
                self._reply(403, {{"error": str(e)}})
            except Exception as e:
                self._reply(500, {{"error": str(e)}})

        elif path == "/project_format":
            fmt = _get_setting("project_format") or {{}}
            self._reply(200, fmt)

        else:
            self._reply(404, {{"error": "not found"}})

    def do_HEAD(self):
        if self.path.startswith("/farm/file/"):
            _farm_serve(self, self.path[len("/farm/file/"):], head=True)
        else:
            self.send_response(404); self.end_headers()

    def do_PUT(self):
        """PUT /farm/upload/<jeton> : source copiée par l'hôte d'un autre nœud (curl -T)."""
        tok = self.path[len("/farm/upload/"):] if self.path.startswith("/farm/upload/") else ""
        _farm_purge_expired()
        with _farm_lock:
            up = _farm_uploads.get(tok)
            if up and up["state"] == "waiting":
                up["state"] = "receiving"
            else:
                up = None
        if not up:
            self._reply(404, {{"error": "jeton inconnu, expiré ou déjà utilisé"}}); return
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            up["state"] = "waiting"
            self._reply(411, {{"error": "Content-Length requis"}}); return
        try:
            final, got = _farm_receive_body(self.rfile, length, _farm_safe_dest(up["dest"]))
            up.update(state="done", path=_rel_media(final), size=got)
            log("ferme : source reçue → %s (%d octets)" % (up["path"], got))
            self._reply(200, {{"ok": True, "path": up["path"], "size": got}})
        except Exception as e:
            up.update(state="failed", error="%s: %s" % (type(e).__name__, e))
            log("ferme : réception échouée (%s) : %s" % (up["dest"], e), "error")
            self._reply(500, {{"error": up["error"]}})

    def do_POST(self):
        body = self._read()
        path = self.path

        if path.startswith("/farm/"):
            if not _farm_authorized(self.headers):
                self._reply(403, {{"error": "ferme : jeton d'orchestrateur requis"}}); return
            try:
                code, resp = _farm_post(path, body)
            except (PlanError, ValueError) as e:
                code, resp = 400, {{"error": str(e)}}
            self._reply(code, resp); return

        if path == "/submit":
            code, resp = _submit(body, trusted=_farm_authorized(self.headers))
            self._reply(code, resp)

        elif path == "/cancel":
            job_id = body.get("id")
            if not job_id:
                self._reply(400, {{"error": "id manquant"}}); return
            try:
                job_id = int(job_id)
            except (TypeError, ValueError):
                self._reply(400, {{"error": "id invalide"}}); return
            rows = _db_rows("SELECT status FROM jobs WHERE id=?", (job_id,))
            if rows and rows[0]["status"] in ("pending", "running"):
                _cancelled.add(job_id)
                _db_exec("UPDATE jobs SET status='cancelled', completed_at=? WHERE id=? AND status IN ('pending','running')",
                         (_now(), job_id))
            with _procs_lock:
                proc = _running_procs.get(job_id)
            if proc:
                try: proc.terminate()
                except Exception: pass
            self._reply(200, {{"ok": True}})

        elif path == "/priority":
            try:
                job_id = int(body.get("id"))
                prio = _parse_priority(body.get("priority"))
            except (TypeError, ValueError):
                self._reply(400, {{"ok": False, "error": "id invalide"}}); return
            except PlanError as e:
                self._reply(400, {{"ok": False, "error": str(e)}}); return
            rows = _db_rows("SELECT status FROM jobs WHERE id=?", (job_id,))
            if not rows:
                self._reply(404, {{"ok": False, "error": "job introuvable"}}); return
            if rows[0]["status"] in _FINISHED:
                self._reply(409, {{"ok": False, "error": "job terminé : la priorité ne change plus rien"}}); return
            _db_exec("UPDATE jobs SET priority=? WHERE id=?", (prio, job_id))
            self._reply(200, {{"ok": True, "priority": prio,
                              "note": "déjà lancé : la priorité ne le préempte pas" if rows[0]["status"] == "running" else None}})

        elif path == "/retry":
            try:
                job_id = int(body.get("id"))
            except (TypeError, ValueError):
                self._reply(400, {{"ok": False, "error": "id invalide"}}); return
            rows = _db_rows("SELECT status, params FROM jobs WHERE id=?", (job_id,))
            if not rows:
                self._reply(404, {{"ok": False, "error": "job introuvable"}}); return
            if rows[0]["status"] not in _FINISHED:
                self._reply(409, {{"ok": False, "error": "job encore actif"}}); return
            # Un job de la FERME se relance depuis la ferme : relancé ici, il tournerait sans
            # elle (source distante expirée, sortie jamais rapatriée).
            if '"_farm_job"' in (rows[0]["params"] or ""):
                self._reply(409, {{"ok": False, "error": "job de la ferme : le relancer depuis la ferme"}}); return
            _cancelled.discard(job_id)
            _db_exec("UPDATE jobs SET status='pending', progress=0, error=NULL, info=NULL, started_at=NULL, "
                     "completed_at=NULL WHERE id=?", (job_id,))
            log("job #%d relancé" % job_id)
            self._reply(200, {{"ok": True}})

        elif path == "/purge":
            sts = body.get("status") or ["done", "cancelled"]
            if isinstance(sts, str):
                sts = [x for x in sts.split(",") if x]
            sts = [x for x in sts if x in _FINISHED]
            if not sts:
                self._reply(400, {{"ok": False, "error": "statuts purgeables : %s" % ", ".join(_FINISHED)}}); return
            # Un job annulé dont le worker n'a pas fini de nettoyer reste : sa ligne disparue, son
            # fichier temporaire n'aurait plus de propriétaire.
            with _claim_lock:
                busy = set(_active)
            ids = [r["id"] for r in _db_rows("SELECT id FROM jobs WHERE status IN (%s)" % ",".join("?" * len(sts)),
                                            tuple(sts)) if r["id"] not in busy]
            for i in ids:
                _db_exec("DELETE FROM jobs WHERE id=?", (i,))
            n = len(ids)
            log("file purgée : %d job(s) %s" % (n, "/".join(sts)))
            self._reply(200, {{"ok": True, "deleted": n}})

        elif path == "/concurrency":
            try:
                n = _set_limit(body.get("max_concurrent"))
            except (TypeError, ValueError):
                self._reply(400, {{"ok": False, "error": "nombre attendu"}}); return
            except PlanError as e:
                self._reply(400, {{"ok": False, "error": str(e)}}); return
            self._reply(200, {{"ok": True, "max_concurrent": n}})

        elif path == "/meta":
            m = body.get("meta")
            if not isinstance(m, (dict, str)):
                self._reply(400, {{"ok": False, "error": "meta : objet clé/valeur attendu"}}); return
            m = _parse_meta(m)
            _set_setting("output_meta", m)
            log("métadonnées des sorties : %d champ(s)" % len(m))
            self._reply(200, {{"ok": True, "meta": m}})

        elif path == "/delete_job":
            job_id = body.get("id")
            if not job_id:
                self._reply(400, {{"error": "id manquant"}}); return
            rows = _db_rows("SELECT status FROM jobs WHERE id=?", (job_id,))
            if rows and rows[0]["status"] == "running":
                self._reply(409, {{"ok": False, "error": "job en cours : l'annuler d'abord"}}); return
            _db_exec("DELETE FROM jobs WHERE id=?", (job_id,))
            self._reply(200, {{"ok": True}})

        elif path == "/watchfolder/add":
            inp_dir = (body.get("input_dir") or "").strip()
            out_dir = (body.get("output_dir") or "").strip()
            op      = (body.get("operation") or "video").strip()
            if not inp_dir or not out_dir:
                self._reply(400, {{"error": "input_dir et output_dir requis"}}); return
            if op not in JOB_TYPES:
                self._reply(400, {{"error": "operation invalide"}}); return
            try:
                _safe(inp_dir, allow_ext=True)
                _safe(out_dir)
                _resolve_presets(op, body.get("params") or {{}})
            except ValueError:
                self._reply(403, {{"error": "chemin invalide"}}); return
            except PlanError as e:
                self._reply(400, {{"error": str(e)}}); return
            if body.get("delete_input") and _is_ext(inp_dir):
                self._reply(400, {{"error": "dossier réseau en lecture seule : la source ne peut pas être supprimée"}}); return
            wf_id = _db_exec(
                "INSERT INTO watchfolders(name,input_dir,output_dir,operation,params,delete_input,enabled) "
                "VALUES(?,?,?,?,?,?,1)",
                (body.get("name") or inp_dir, inp_dir, out_dir, op,
                 json.dumps(body.get("params") or {{}}),
                 1 if body.get("delete_input") else 0))
            self._reply(200, {{"ok": True, "id": wf_id}})

        elif path == "/watchfolder/delete":
            wf_id = body.get("id")
            if not wf_id:
                self._reply(400, {{"error": "id manquant"}}); return
            _db_exec("DELETE FROM watchfolders WHERE id=?", (wf_id,))
            try: os.remove(_wf_seen_path(int(wf_id)))
            except Exception: pass
            self._reply(200, {{"ok": True}})

        elif path == "/watchfolder/toggle":
            wf_id = body.get("id")
            if not wf_id:
                self._reply(400, {{"error": "id manquant"}}); return
            _db_exec("UPDATE watchfolders SET enabled = 1 - enabled WHERE id=?", (wf_id,))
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


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    # /probe peut lancer idet (quelques secondes) : il ne doit pas bloquer /state ni /jobs.
    daemon_threads = True


# ─── Init et démarrage ────────────────────────────────────────────────────────
try:
    os.makedirs(MEDIA_ROOT, exist_ok=True)
    _db().close()
except Exception as e:
    log("DB init error: %s" % e, "error")

# Remettre les jobs "running" au statut "pending" (redémarrage container), après avoir supprimé
# le fichier temporaire que leur ffmpeg interrompu a laissé (`.<nom>.job<id>.part.<ext>`).
try:
    for _j in _db_rows("SELECT id, output FROM jobs WHERE status='running'"):
        try:
            _d = os.path.dirname(_safe(_j["output"]))
            for _f in glob.glob(os.path.join(glob.escape(_d), ".*.job%d.part*" % _j["id"])):
                os.remove(_f)
                log("job #%d : temporaire d'un encodage interrompu supprimé (%s)" % (_j["id"], os.path.basename(_f)))
        except Exception as _e:
            log("job #%d : nettoyage du temporaire impossible : %s" % (_j["id"], _e), "warning")
    _db_exec("UPDATE jobs SET status='pending', progress=0, started_at=NULL WHERE status='running'")
except Exception:
    pass

try:
    _load_limit()
except Exception:
    pass
log("transcoder %s prêt (media_root=%s, %d job(s) simultané(s))" % (PLUGIN_VERSION, MEDIA_ROOT, _limit))

threading.Thread(target=lambda: HTTPServer(("0.0.0.0", int(CONFIG.get("metrics_port") or 8080)), MetricsHandler).serve_forever(), daemon=True).start()
threading.Thread(target=lambda: _ThreadingHTTPServer(("0.0.0.0", int(CONFIG.get("control_port") or 8082)), ControlHandler).serve_forever(), daemon=True).start()

# POOL_MAX workers dormants ; c'est _limit (réglable à chaud) qui borne combien travaillent.
for _i in range(POOL_MAX):
    threading.Thread(target=_job_worker, daemon=True).start()

threading.Thread(target=_wf_scanner, daemon=True).start()

while True:
    time.sleep(5)
