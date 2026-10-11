# Transcoder

Convertit des fichiers vidéo/audio depuis `/mnt/media` — ou depuis un dossier réseau accordé au
projet (`/mnt/ext`, lecture seule). File de jobs persistante, watchfolders automatiques, presets
broadcast.

## Opérations

| Mode | Entrée | Sortie |
|------|--------|--------|
| Vidéo → Vidéo | Fichier vidéo | selon le preset (MXF, MOV, MP4, MKV) |
| Audio → Audio | Fichier audio | AAC / MP3 / WAV / FLAC / Opus |
| Extraire audio | Fichier vidéo | WAV / AAC / MP3 / FLAC |
| Audio → Vidéo | Fichier audio | MP4 (slate texte centré sur fond coloré) |

## Presets vidéo

| Famille | Presets | Conteneur | Audio | Entrelacé |
|---------|---------|-----------|-------|-----------|
| Livraison MXF | XDCAM HD422 50 Mb/s · AVC-Intra 50 / 100 / 200 | MXF | PCM 24/48, une piste mono par canal | oui |
| ProRes | Proxy · LT · 422 · HQ · 4444 | MOV | PCM 24/48, pistes conservées | oui |
| DNxHD / DNxHR | DNxHD SQ / HQ / HQX (1080) · DNxHR LB / SQ / HQ / HQX | MOV | PCM 24/48, pistes conservées | DNxHD oui, **DNxHR non** |
| H.264 / H.265 | Proxy · Standard · HQ · H.265 | MP4 | AAC stéréo | H.264 oui, **H.265 non** |
| Archive | FFV1 10 bits sans perte | MKV | PCM 24/48, pistes conservées | oui |

**Géométries normatives** — le preset les impose : XDCAM HD422 et AVC-Intra 100 = 1920×1080 ou
1280×720 ; AVC-Intra 50 = 1440×1080 ou 960×720 (anamorphique) ; AVC-Intra 200 et DNxHD = 1920×1080.
Une autre résolution demandée est refusée, avec le message.

Un codec qui ne sait pas coder l'entrelacé (DNxHR, H.265) **refuse** une cadence entrelacée ; laissé
à « Comme la source », il désentrelace une source entrelacée à la même cadence d'images, et le
signale.

## Cadence et balayage

**Cadence** suit la convention de Réglages → Vidéo : l'entrelacé compte les **champs** (`50i` =
25 images/s). Le **balayage source** est lu dans le fichier, sinon **détecté** par analyse (idet),
ou forcé à la main.

- Entrelacé → entrelacé, même format : rien n'est touché.
- Changement de taille ou de cadence d'une source entrelacée : désentrelacement par champ (bwdif),
  puis réentrelacement à la trame haute.
- Progressif → entrelacé à cadence égale (25p → 50i) : PsF, l'image reste entière.
- 50p → 50i : un champ par image.
- Toute autre conversion répète ou supprime des images — le job le signale.

La colorimétrie de sortie est étiquetée (BT.709 en HD/UHD, BT.601 en SD), et la matrice est
convertie quand l'échelle franchit SD ↔ HD.

## Audio

**Disposition** : *Selon le preset* (cf. tableau), *pistes telles quelles*, *une piste mono par
canal*, *programme stéréo* (les deux premiers canaux de la source, qu'ils soient dans une piste
stéréo, deux pistes mono ou une piste 8 canaux), *une piste polyphonique*, *sans audio*. Un
conteneur à piste unique (WAV, MP3, M4A…) reçoit une piste polyphonique en sans perte, sinon le
programme stéréo.

**EBU R128** : mesure du programme stéréo (loudness intégrée + crête vraie), puis gain linéaire
appliqué à toutes les pistes pour atteindre −23 LUFS. Le gain est plafonné pour ne pas dépasser
−1 dBTP ; le job indique alors la loudness réellement atteinte.

## Plage

**Entrée / Sortie** : secondes (`12.5`) ou `HH:MM:SS.ms`. Le timecode à images (`HH:MM:SS:FF`)
est refusé plutôt que deviné.

## Format du projet

Le bouton **Format du projet** définit les valeurs par défaut (résolution, cadence, codecs,
loudness) appliquées à chaque nouveau job. Surchargeables job par job.

## File d'attente

Les jobs survivent au redémarrage du conteneur (base SQLite) — un job encore `running` au
redémarrage repart en `pending` et sera retraité (son fichier temporaire est supprimé).

**Ordre** : en cours, puis en attente dans l'ordre où ils seront servis, puis terminés du plus
récent au plus ancien. **Recherche** par nom de fichier, **filtres** par statut (avec leurs comptes)
et par mode.

**Détail** : un clic sur une ligne déplie tout ce que l'on sait du job — chemins, demande, ce que le
job fait réellement (format source → sortie, disposition audio, loudness, écarts ⚠), source
analysée, horaires (attente en file, durée), et pendant l'encodage : progression, temps restant,
vitesse par rapport au temps réel, fps, débit. Le journal ffmpeg et la commande exacte sont en bas.

**Priorité** : urgente, haute, normale, basse. La file sert la plus haute d'abord, puis l'ordre
d'arrivée. Elle se change tant que le job attend ; un job déjà lancé n'est pas interrompu.

**Jobs simultanés** (1 à 8, réglable à chaud dans la barre de la file) : nombre de conversions
menées en même temps. La valeur est conservée par le conteneur. Baisser la limite n'interrompt
aucun job lancé. Plus de jobs simultanés ne donne pas plus de cœurs : cela découpe les mêmes cœurs
en parts plus petites (cf. Ressources).

## Ressources

Deux réglages, à deux endroits :

- **Combien de cœurs pour le transcoder** — page Containers, volet **Ressources** du conteneur,
  **Mode CPU** :
  - *Partagé* (défaut) : le transcoder tourne sur le pool commun du nœud, en priorité basse ; il
    prend ce que les conteneurs temps réel laissent. « Cœurs » y est un plafond.
  - *Réservé* : il reçoit « Cœurs » cœurs **à lui seul**, retirés du pool des autres conteneurs.
    Pour consacrer tout un nœud au transcodage, donner le nombre de cœurs de son pool.

  Changer ce réglage recrée le conteneur (quelques secondes ; la file et les réglages survivent,
  un job en cours repart du début).
- **Comment ils se partagent entre jobs** — **Jobs simultanés**, dans la barre de la file. Chaque
  job reçoit *cœurs utilisables ÷ jobs simultanés* threads : 16 cœurs et 4 jobs → 4 threads par job.
  La barre affiche « 16 cœurs · 4 par job ».

**Relancer** remet un job terminé, en échec ou annulé en file. **Purger** retire de la liste les
jobs terminés et annulés ; les fichiers produits restent.

**Jamais d'écrasement** : un nom déjà pris devient `nom_1`, `nom_2`… La sortie s'écrit dans un
fichier caché renommé à la fin : un fichier visible est complet, un échec ou une annulation ne
laisse rien.

## Watchfolders

Surveille un dossier entrant (sous `/mnt/media`, ou `/mnt/ext/…`) toutes les 10 secondes. Crée
automatiquement un job pour chaque nouveau fichier stable (taille identique sur 2 scans
consécutifs). Un fichier traité n'est pas retraité, sauf s'il est remplacé (taille ou date
différente). **Supprimer la source** s'applique après un succès seulement, et jamais sur un
dossier réseau (lecture seule).

## Macros

Action **Lancer une conversion** (opération, source, priorité, preset, cadence, audio, loudness,
points, dossier), **Jobs simultanés**, **Changer la priorité d'un job**, **Relancer un job**,
**Purger la file**, **Annuler un job**, bascule de watchfolder. États lisibles en condition : jobs en
cours / en attente / en échec, jobs simultanés autorisés, dernier job terminé (numéro, statut).

## Notes

- Nécessite `ffmpeg` et `ffprobe` dans le conteneur (présents dans l'image média `bobi-media`).
