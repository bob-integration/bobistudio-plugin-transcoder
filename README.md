# Transcoder — la conversion de fichiers de Bobi.Studio

*[English version](README.en.md)*

Convertit des fichiers vidéo et audio. Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `plugins/transcoder/`.

## Ce que ça fait

Une file de travaux persistante : vidéo vers vidéo, audio vers audio, extraction du son, ou son vers vidéo (un carton sur fond de couleur). Les sources viennent du volume média du nœud ou d'un dossier réseau accordé au projet.

La file survit au redémarrage du conteneur. Chaque travail a sa priorité ; un clic déplie tout ce qu'on sait de lui : format source et sortie, écarts signalés, progression, vitesse par rapport au temps réel, journal et commande exacte.

## Préréglages

| Famille | Préréglages | Conteneur |
| --- | --- | --- |
| Livraison MXF | XDCAM HD422 50 Mb/s, AVC-Intra 50 / 100 / 200 | MXF |
| ProRes | Proxy, LT, 422, HQ, 4444 | MOV |
| DNxHD / DNxHR | SQ, HQ, HQX ; LB, SQ, HQ, HQX | MOV |
| H.264 / H.265 | Proxy, Standard, HQ, H.265 | MP4 |
| Archive | FFV1 10 bits sans perte | MKV |

Les géométries normatives sont imposées : une résolution qu'un format n'autorise pas est refusée, avec le message.

## Cadence, balayage, couleur

L'entrelacé est respecté : une conversion qui n'en a pas besoin n'y touche pas, et un changement de taille ou de cadence désentrelace champ par champ puis réentrelace. Un codec qui ne sait pas coder l'entrelacé le refuse au lieu de le dégrader en silence. Toute conversion qui répète ou supprime des images le signale.

La colorimétrie de sortie est étiquetée, et la matrice convertie quand on passe de la SD à la HD.

## Audio

Pistes conservées en PCM 24 bits, une piste mono par canal, programme stéréo, piste polyphonique ou sans son. Normalisation **EBU R128** à −23 LUFS, plafonnée à −1 dBTP.

## Base des médias

Une sortie est une **version** du média source, ou une **nouvelle fiche** reliée à son original. Le Player choisit tout seul la version au format de sa sortie. Un travail refait remplace sa sortie : une version n'est jamais doublée, et aucun autre fichier n'est écrasé. Un fichier visible est complet : la sortie s'écrit à part et n'apparaît qu'une fois finie.

Le Transcoder fait aussi les **proxys de lecture** de la base des médias, et leur planche d'images.

## Ferme de transcodage

Plusieurs transcoders, sur plusieurs nœuds, partagent une file commune. Un travail va de préférence au nœud qui porte la source ; ailleurs, la source est lue à distance ou copiée, et la sortie revient à côté d'elle.

## Dossiers de dépôt

Un dossier surveillé crée un travail pour chaque nouveau fichier stable.

## Macros et contrôle externe

Neuf actions sont publiées aux macros et aux déclencheurs — lancer une conversion, priorité, relancer, annuler, purger, travaux simultanés, dossiers de dépôt — et l'état de la file se lit en condition. La ferme s'y ajoute comme un service.

## Prérequis

Image média `bobi-media` sur le nœud.

## Ressources

En mode partagé, le Transcoder tourne en priorité basse sur le pool commun et prend ce que le temps réel laisse. En mode réservé, il reçoit des cœurs à lui seul. Les cœurs se partagent entre les travaux simultanés (1 à 8).

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
