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

## Métadonnées des sorties

Les métadonnées écrites dans les sorties se règlent par un **formulaire** : les champs de la base des médias (titre, description, mots-clés, champs personnalisés) et des lignes libres. Elles s'appliquent à chaud, au réglage comme par dossier de dépôt. Chaque sortie entre dans la base des médias, comme version du média source, avec son sidecar complet : traitement, loudness, durées, commande et versions. Pour un dossier de dépôt, la fiche dit aussi d'où elle arrive (dossier, fichier déposé, taille, date). Le fichier déposé lui-même n'entre pas dans la base.

## Proxy de lecture

Préréglage **fixe** « Proxy de lecture » réservé à la base des médias : MP4 H.264 en 540 lignes, une image clé par seconde, lecture rapide (faststart), AAC stéréo 128 kb/s ; M4A pour un média audio seul. Il n'est pas proposé dans la liste des préréglages : la base des médias le demande par la ferme de transcodage, en **priorité basse**, avec une sortie imposée dans le dossier caché `.proxies` à côté de l'original, sans sidecar. Un transcoder inscrit à la ferme **sans projet** est nécessaire : sans lui, la demande attend (« en attente d'un transcoder » dans la fiche du média et dans la ferme). Mettre ce transcoder à jour (0.10.0 ou plus) avant d'activer les proxys.

**Planche d'images** (0.11.0) : à la fin d'un proxy vidéo, le transcoder en tire aussi une planche — jusqu'à 120 images réparties sur la durée (au plus une par seconde), 320 px de large, en une seule image JPEG — que la bibliothèque des médias affiche en mode « Pellicule ». Seules les images clés du proxy sont décodées : mesuré le 2026-10-12 sur un R620, 15 s pour un programme de 12 min (planche de 1 Mo), 1 s pour un clip de 10 s. Pour un proxy fait avant cette version, la base des médias demande une planche seule (job « Planche d'images », priorité basse) : Réglages → Base des médias → Proxys → « Préparer les planches manquantes ». La planche est gardée par l'orchestrateur ; rien ne reste sur le nœud.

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

**Une sortie est une VERSION du média source** (0.13.0) : elle n'ouvre pas de nouvelle fiche, elle
se range sous celle de la source, à côté de l'original, dans l'onglet « Versions ». Son nom de
fichier porte le MÊME code que la source (les 6 premiers caractères de son identité), suivi de la
clé de la version, le nom court du préréglage : `interview__3f9a1c.mov` donne
`interview__3f9a1c_h264.mp4`, `interview__3f9a1c_xdcam.mxf`. Le paramètre **Version** impose une
autre clé (minuscules et chiffres, une lettre d'abord). Dans le cas rare où un autre média occupe
déjà ce nom, le code passe à 8 caractères. Les proxys de lecture suivent leur média
(`.proxies/<base>__<code>_proxy.mp4`). Code et clé de version sont retirés quand le fichier sort du
nœud (export de projet, téléchargement).

**Le même job refait** (même source, même version) retrouve son fichier et le **remplace** : une
version n'est jamais doublée. Une source sans identité (dossier de dépôt, partage réseau) reçoit
une identité tirée de son contenu : la base range la sortie sous le média de ce contenu s'il est
connu ; sinon la fiche naît de la version, et la source importée plus tard en devient l'original.

**Jamais d'écrasement d'un autre fichier** : un nom pris par un autre fichier devient `nom_1`,
`nom_2`… La sortie s'écrit dans un fichier caché renommé à la fin : un fichier visible est complet,
un échec ou une annulation ne laisse rien.

## Ferme de transcodage

Médias → **Ferme de transcodage** : une file commune à plusieurs transcoders, sur plusieurs nœuds.
Un transcoder y participe s'il est **inscrit** (case de la liste des transcoders) ; il ne prend que
les jobs de son projet, et seulement quand il a une place (jobs simultanés − en cours − en attente
dans sa propre file). Sa file, ses watchfolders et ses réglages restent les siens.

Où le job tourne dépend de la source :

| Source | Transcoder choisi | Lecture | Sortie |
|--------|-------------------|---------|--------|
| Dossier réseau | tout inscrit dont le nœud monte ce partage | sur place | sur le nœud du transcoder |
| Volume d'un nœud | de préférence un inscrit de ce nœud | sur place | sur ce nœud |
| Volume d'un autre nœud, où tourne un transcoder du projet | un inscrit ailleurs | **à distance, sans copie** (HTTP) | rapatriée sur le nœud de la source |
| Volume d'un autre nœud, sans transcoder | un inscrit ailleurs | **copiée** par l'hôte du nœud source | rapatriée sur le nœud de la source |

**Nouvelle fiche ou version.** La sortie devient au choix une **nouvelle fiche** dans la base des
médias, reliée à son original (sa fiche dit « Source : … », celle de l'original liste ses dérivés),
nommée `clip_prores4444__<code>.mov` ; ou une **version** de la même fiche (`clip__<code>_prores4444.mov`),
que le Player choisit tout seul quand elle est au format de sa sortie. La fenêtre « Transcoder… »
propose la nouvelle fiche par défaut ; le paramètre `as` (`asset` ou `version`) vaut `version` pour une
conversion lancée autrement (page du transcoder, macro, dossier de dépôt). Un job refait remplace sa
sortie dans les deux cas.

**Ranger dans un bin.** La fenêtre propose un **bin** de destination (celui d'où l'on lance, par
défaut) : la fiche produite — la nouvelle, ou celle de l'original pour une version — y est rangée
quand le travail est terminé et le fichier indexé, pas avant. Le **dossier** sur le disque n'est
qu'un réglage avancé.

**Lancer des travaux.** Page de la ferme : choisir le projet et le volume, **cocher** un ou plusieurs
fichiers (la sélection reste d'un dossier à l'autre ; « Tout cocher ici »), puis **Transcoder la
sélection…**. Gestionnaire de médias : **Transcoder…** dans le menu d'un média ou d'une sélection,
et **Transcoder tout le contenu…** au clic droit d'un bin (avec ses sous-bins si la case « Avec le
contenu des sous-bins » est cochée). Les deux ouvrent la même fenêtre : opération, preset, cadence,
audio, loudness, priorité ; **dossier de sortie** à côté de la source (défaut, pour un média de la
base), ou choisi parmi les dossiers qui existent — on peut y créer un sous-dossier, il naît avec la
première sortie ; et la liste des **fichiers produits**, nom compris, avant de lancer (le code du
média et la clé de version : `clip__a1b2c3_h264.mp4` ; `······` pour un fichier hors de la base,
dont le code n'est connu qu'au lancement ; « remplace la version existante » quand le média l'a
déjà). Un job par fichier ; une source refusée (partagée en lecture seule, sans copie présente) est
dite par son nom sans empêcher les autres.

Le détail d'un job de la ferme dit quel transcoder l'a fait et comment il a lu la source. Une
sortie rapatriée garde son sidecar (elle se range comme version du média source dans la base des médias). Un job
dont le transcoder devient injoignable repart en file (trois fois au plus) ; un job refusé
(preset impossible, source absente) échoue tout de suite, avec le message du transcoder.

La ferme exige un conteneur redéployé avec un jeton d'orchestrateur : la liste l'indique
(« à redéployer ») sinon.

**Macros** : la ferme apparaît comme un service, « Ferme de transcodage ». Actions : *Lancer un
job* (source, fichier, opération, preset, cadence, audio, loudness, priorité, dossier de sortie ;
le n° du job est rangé dans une variable, `farm_job` par défaut), *Annuler*, *Relancer*, *Changer
la priorité* d'un job (n° par défaut : `{{farm_job}}`), *Purger*, et — macros système seulement —
*Inscrire / retirer un transcoder*. États lisibles en condition ou en déclencheur, bornés au projet :
jobs en attente, en cours, en échec, terminés, dernier job (n°, statut, sortie), transcoders prêts.
Exemple : lancer, puis *attendre* « Ferme · Dernier job : statut = done ».

## Watchfolders

Surveille un dossier entrant (sous `/mnt/media`, ou `/mnt/ext/…`) toutes les 10 secondes. Crée
automatiquement un job pour chaque nouveau fichier stable (taille identique sur 2 scans
consécutifs). Un fichier traité n'est pas retraité, sauf s'il est remplacé (taille ou date
différente). **Supprimer la source** s'applique après un succès seulement, et jamais sur un
dossier réseau (lecture seule).

## Macros

Action **Lancer une conversion** (opération, source, priorité, preset, cadence, audio, loudness,
points, dossier, version), **Jobs simultanés**, **Changer la priorité d'un job**, **Relancer un job**,
**Purger la file**, **Annuler un job**, bascule de watchfolder. États lisibles en condition : jobs en
cours / en attente / en échec, jobs simultanés autorisés, dernier job terminé (numéro, statut).

## Notes

- Nécessite `ffmpeg` et `ffprobe` dans le conteneur (présents dans l'image média `bobi-media`).
