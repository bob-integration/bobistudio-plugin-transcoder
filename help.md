# Transcoder

Convertit des fichiers vidéo/audio depuis `/mnt/media`. File de jobs persistante, watchfolders automatiques, presets broadcast (ProRes, DNxHD, AVC-Intra).

## Opérations

| Mode | Entrée | Sortie |
|------|--------|--------|
| Vidéo → Vidéo | Fichier vidéo | MP4 / MOV / MKV / MXF |
| Audio → Audio | Fichier audio | AAC / MP3 / WAV / FLAC / Opus |
| Extraire audio | Fichier vidéo | WAV / AAC / MP3 / FLAC |
| Audio → Vidéo | Fichier audio | MP4 (slate texte centré sur fond coloré) |

## Presets vidéo

| Preset | Codec | Usage |
|--------|-------|-------|
| H.264 Proxy | libx264 veryfast crf 28 | Proxy offline |
| H.264 Standard | libx264 medium crf 23 | Master standard |
| H.264 HQ | libx264 slow crf 18 | Master HQ |
| H.265 Standard | libx265 medium crf 28 | Distribution |
| ProRes HQ | prores_ks profile 3 | Post-production |
| FFV1 Lossless | ffv1 | Archivage |
| DNxHD SQ / HQ / HQX | dnxhd 115/175/220 Mb/s | Avid — **1080p uniquement** |
| AVC-Intra 50 / 100 | libx264 intra-only | Panasonic compatible |

> **DNxHD** : combinaisons résolution × fps × bitrate strictement standardisées. Hors 1920×1080, ffmpeg refusera.

## Format du projet

Le bouton **Format du projet** définit les valeurs par défaut (résolution, fps, codec) appliquées à chaque nouveau job. Surchargeables job par job.

## File d'attente

Les jobs survivent au redémarrage du conteneur (base SQLite) — un job encore `running` au
redémarrage repart en `pending` et sera retraité. La progression ffmpeg est affichée en
temps réel. En cas d'échec, le message ffmpeg est visible directement dans la table.

**Jobs parallèles** (`max_concurrent`, 1 à 4, défaut 1) : nombre de transcodages ffmpeg
simultanés. Le conteneur tourne en priorité **batch** (déclassé face aux conteneurs
temps réel du même nœud) — monter ce nombre accélère la file mais n'a d'effet que si le
nœud a les cœurs disponibles ; ça ne vole rien à la production, ça attend son tour.

## Watchfolders

Surveille un dossier entrant toutes les 10 secondes. Crée automatiquement un job pour chaque nouveau fichier stable (taille identique sur 2 scans consécutifs). Les fichiers traités sont mémorisés — jamais retraités.

## Notes

- Nécessite `ffmpeg` et `ffprobe` dans le conteneur (présents par défaut dans l'image média `bobi-media`)
- La résolution est libre : passthrough, presets UHD/HD/SD, ou saisie W×H
