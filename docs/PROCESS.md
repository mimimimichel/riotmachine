# Le process de production d'un clip

Ce document est la référence. Le code, les consignes des agents (`CLAUDE.md`,
`.claude/agents/`) et la régie l'appliquent. Quand le process change, on modifie
d'abord ce document, puis le reste.

Dernière mise à jour : 28 novembre 2026.

## 1. Les rôles

| Qui | Rôle |
|---|---|
| **Michael** | Scénariste et réalisateur. Il écrit le concept, fixe le découpage et les timecodes, valide à chaque porte. Lui seul valide. |
| **Orchestrateur** | Chef de production (Claude Code, `CLAUDE.md`). Il fait avancer les plans, distribue le travail aux agents, trie les retours de Michael. |
| **script-doctor** | Lit le dossier, complète le découpage (cadrage, mouvement, caméra, plan chanté). Ne crée ni ne déplace aucun plan. |
| **storyboard** | Écrit le prompt et lance le visuel draft de chaque plan. |
| **controleur** | Contrôle indépendant avant Michael : identité, anatomie, artefacts, fidélité de la HD. Ne juge pas les choix artistiques. |
| **routeur** | Choisit le fournisseur et le modèle vidéo de chaque plan, le moins cher qui fera le travail, avec sa raison. |
| **prompteur** | Écrit le prompt vidéo adapté au modèle choisi. |
| **finition** | Dépanne la vidéo HD et le lip-sync. |
| **directeur-casting** | Génère le pack de référence d'un personnage d'après les instructions de Michael. |
| **Worker** | Programme qui tourne en continu. Il suit les générations, lance les étapes automatiques, envoie les notifications et réveille les agents. Il ne prend aucune décision. |

## 2. Vocabulaire

| Terme | Sens |
|---|---|
| **Clip** | Un morceau mis en images. Il vit dans le Studio. |
| **Bloc** | Une partie du morceau : intro, couplet 1, refrain… Il regroupe plusieurs plans. |
| **Plan** | Un plan du clip, avec un début et une fin fixés par Michael. |
| **Visuel draft** | L'image de travail d'un plan, en 1K. Elle sert à valider le cadrage, la pose, la lumière. |
| **Visuel HD** | Le visuel draft validé, agrandi sans être redessiné. C'est l'image de départ de la vidéo. |
| **Plan vidéo** | Le fournisseur, le modèle, le prompt vidéo et le coût estimé d'un plan, présentés à Michael avant toute dépense vidéo. |
| **Vidéo draft** | La première vidéo du plan, en basse résolution quand le modèle le permet. |
| **Vidéo HD** | La vidéo draft validée, agrandie (ou déjà en qualité finale selon le modèle). |
| **Lip-sync** | La bouche recalée sur la voix, pour les plans chantés. |
| **Canon** | L'image de vérité d'un personnage. Référence n°1 de toutes les générations. |
| **Pack** | Les images de référence d'un personnage : angles, silhouette, expressions, lumières, détails. |
| **Version** | Un état figé d'un personnage (canon + pack + ADN). Un clip utilise une version validée. |

## 3. Les étapes d'un clip

```
1 Concept ─▶ 2 Découpage ─▶ 3 Visuel draft ─▶ 4 Visuel HD ─▶ 5 Plan vidéo ─▶ 6 Vidéo draft ─▶ 7 Vidéo HD + lip-sync ─▶ 8 Montage
   Michael     Michael          storyboard        auto            routeur          auto               auto                  auto
               script-doctor    controleur        controleur      prompteur        controleur
   ─────────  [valide]          [valide]          [valide]        [valide]         [valide]           [valide]
```

Après le découpage, chaque plan avance à son rythme, plan par plan. Un plan peut
être en vidéo pendant qu'un autre est encore en visuel draft.

### Étape 1 : Concept

- **Entrée** : le morceau (export Suno), la voix isolée (stem « vocals », pour le
  lip-sync), le pitch, le concept, le dossier de réalisation (direction
  artistique, storytelling, plans, références, infos clés ; PDF, Word, texte ou
  images), les paroles, le casting, le format de l'image, le budget de génération.
- **Où** : régie → Studio → Nouveau clip, puis onglet **Dossier**.
- **Sortie** : le dossier du clip (`studio/clips/<clip>/`). Chaque document reçoit
  une version texte que les agents lisent.

### Étape 2 : Découpage

Baseline de Michael (R-A3) : ce que Michael écrit (`script` d'un plan, `brief`
d'un bloc) est stocké à part et jamais modifié par un agent. Les agents écrivent
la version de production (`description`, `intention`) : ses mots tels quels,
puis leurs compléments. Tant qu'aucun agent n'a transformé la production, elle
suit le texte de Michael. Après, un changement de son texte laisse la production
en place, la marque « à mettre à jour » dans la régie et rappelle le script-doctor.

Identifiants stables (R-A2) : chaque plan et chaque bloc gardent leur `id` à
travers toutes les éditions du découpage, avec leur statut, leurs images, leurs
retours et leur historique. Un plan retiré du découpage qui a déjà des images ou
des vidéos n'est pas effacé : il sort de la timeline et du montage, ses assets
restent, et « Plans retirés » en bas du Découpage le restaure. Un plan sans
asset est supprimé réellement.

- **Michael** saisit ses blocs et leurs plans avec les timecodes (onglet
  **Découpage**), ou les met dans son dossier. Les timecodes viennent de lui,
  en écoutant le morceau. Aucun agent ne les invente.
- **Michael** clique « Envoyer au script doctor » (onglet Dossier).
- **script-doctor** lit tout le dossier, reprend les blocs et plans tels quels,
  complète chaque plan (cadrage, mouvement, caméra, personnages, plan chanté,
  intention du bloc) et écrit ses remarques dans `script/notes.md`.
- **Porte : Michael valide le découpage**, le corrige directement, ou demande des
  changements. Une fois validé, le découpage ne se modifie plus que plan par plan.

### Étape 3 : Visuel draft

- **storyboard** écrit le prompt (en anglais) à partir du plan, de l'intention du
  bloc, du dossier et de la canon des personnages, puis lance la génération.
- **controleur** vérifie identité, anatomie, artefacts et respect du plan. En cas
  de refus, le storyboard recommence (2 essais automatiques), puis le plan passe
  quand même à Michael avec la remarque.
- **Porte : Michael valide le visuel** ou écrit ce qu'il veut changer.

### Étape 4 : Visuel HD

- **Automatique** : le visuel validé est agrandi par un outil fidèle (Topaz haute
  fidélité, retouche des visages coupée, 0,08 $ ; second essai avec SeedVR).
- **controleur** compare la HD au visuel validé : visage, regard, peau, cheveux,
  tenue, décor doivent être identiques.
- **Porte** (R-F7, depuis le 06/11/2026) : Michael valide toujours la HD, au
  curseur, ce qui clôt la partie visuelle du plan. Il choisit « Valider le visuel
  HD », « Garder le visuel draft » ou « Demander une modif ». La remarque du
  contrôleur s'affiche au-dessus quand il a vu un écart.
- Sans visuel HD sur le clip (réglage de l'onglet Dossier), l'étape est passée :
  le visuel draft sert d'image de départ.

### Étape 5 : Plan vidéo

- **routeur** choisit le fournisseur et le modèle (voir section 5) et donne sa
  raison en une phrase.
- **prompteur** écrit le prompt vidéo en suivant le guide du modèle choisi.
- **Porte : Michael valide le plan vidéo.** Il voit l'image de départ, le modèle,
  la raison, le coût estimé (vidéo draft, vidéo HD, lip-sync) et le prompt. Il peut
  changer de modèle ou retoucher le prompt. **Rien n'est dépensé avant.**

### Étape 6 : Vidéo draft

- **Automatique** : le worker lance la vidéo dès la validation du plan vidéo.
- **controleur** regarde trois images extraites (anatomie, visage qui se
  déforme, artefacts). Un essai automatique en cas de refus.
- **Porte : Michael valide la vidéo draft** (« Lire dans le morceau » la joue
  calée sur la musique).

### Étape 7 : Vidéo HD et lip-sync

- **Automatique** : agrandissement de la vidéo draft validée (donc identique à ce
  qui a été validé), ou rendu final direct pour les modèles sans basse résolution.
  Puis lip-sync sur la voix isolée pour les plans chantés.
- **Porte : Michael valide le final.**

### Étape 8 : Montage

- « Monter le clip » assemble la meilleure version disponible de chaque plan sur
  le morceau, à tout moment. Dès les visuels, cela donne une animatique.

## 4. Les retours de Michael

Michael écrit simplement ce qu'il veut. L'orchestrateur choisit la route :

| Route | Quand | Le plan repart en |
|---|---|---|
| `storyboard` | Le visuel ne va pas : composition, décor, tenue, visage, lumière | Visuel draft |
| `hd` | Seule la HD a perdu ou changé quelque chose | Visuel HD |
| `prompteur` | Le mouvement, l'action ou la caméra ne vont pas | Plan vidéo (revalidé par Michael) |
| `routeur` | Rendu technique insuffisant (mains, morphing, flou), ou modèle contesté | Plan vidéo, palier supérieur (revalidé) |
| `finition` | Seule la vidéo HD ou le lip-sync pose problème | Vidéo HD |
| `script` | Le plan lui-même change (idée, durée) | Visuel draft |

Le commentaire de Michael est recopié dans les notes du plan. Tous les agents le
lisent en priorité.

Michael peut aussi corriger une étape déjà validée (R-B7) : dans le plan, sur le
visuel draft, le visuel HD ou le plan vidéo, « Demander une modif de ce visuel ».
Le retour arrive déjà trié (route `storyboard`, `hd` ou `prompteur`), l'orchestrateur
n'a rien à router. Ce qui avait été produit après (HD, vidéos) passe en `superseded`,
la demande de dépense en attente est annulée, et la chaîne se rejoue avec les
validations habituelles. La note commence par « Modif du visuel draft : ».

Dans la régie, le détail d'un plan est un parcours guidé (R-F7) : la frise en tête
(Visuel : draft, HD ; Vidéo : draft, HD, lip-sync) dit où en est le plan et qui agit,
puis trois sections dans l'ordre, « Le plan », « Visuel » et « Vidéo ». Refuser une
vidéo draft propose d'abord de corriger le visuel de départ (même mécanique que R-B7).

Michael peut écarter une proposition (R-B8) : elle passe en `rejected` avec l'erreur
« Écartée par Michael ». Plus aucune proposition de visuel : le plan repart en
`image_todo` chez le storyboard. Plus aucune HD ou vidéo à valider : le plan passe en
`change_requested` avec un retour « J'ai écarté la … », à trier comme les autres.

## 5. Le choix du fournisseur et du modèle

**Règle : le modèle le moins cher qui est adapté au besoin du plan.**

1. Le besoin vient du plan : mouvement (fixe, faible, moyen, fort), cadrage,
   nombre de personnages. Les règles de `config/models.yaml` en déduisent un
   palier : `eco` (plans calmes, gros plans, objets), `standard` (marche, gestes,
   cheveux et tissus en mouvement), `premium` (danse, chorégraphie, plans larges
   animés, plusieurs personnages).
2. Chaque modèle déclare les paliers qu'il sait tenir. Parmi les modèles des
   fournisseurs branchés qui tiennent le palier, on prend le moins cher pour la
   durée du plan.
3. Le routeur peut s'écarter de cette règle s'il a une raison (retour de Michael
   sur un plan semblable, défaut connu d'un modèle). Il l'écrit.
4. Michael voit tous les modèles avec leur coût pour ce plan et peut en choisir
   un autre avant de valider.

Les offres des revendeurs et des modèles non éprouvés sont marquées « à
tester » : jamais choisies automatiquement, mais proposées à Michael dans le plan
vidéo. On retire la marque une fois la qualité vérifiée.

**Période de rodage.** Les prix et les forces des modèles bougent vite. Pendant
le rodage, on regarde au cas par cas. Le carnet de rodage (`riot rodage`) tire de
l'historique, pour chaque modèle : combien de vidéos draft validées du premier
coup, combien refaites, pour quels types de plans, avec les commentaires de
Michael. Le routeur le consulte avant de choisir. Les leçons durables sont
reportées dans la section 8 de ce document et dans `config/models.yaml`
(paliers tenus, guide de prompt).

Les fournisseurs, leurs clés et leurs modèles sont décrits dans
[FOURNISSEURS.md](FOURNISSEURS.md).

## 6. Le budget

- Chaque clip a un budget de génération (80 $ par défaut), modifiable dans
  l'onglet Dossier.
- Avant chaque génération, la machine vérifie que le coût estimé ne fait pas
  dépasser le budget. Sinon elle s'arrête et prévient Michael.
- Une alerte part à 80 % du budget.
- Les validations du plan vidéo affichent le coût avant toute dépense vidéo.
- Ce budget ne concerne que les générations (fournisseurs). Les agents Claude n'ont aucun plafond en dollars (abonnement Max) ; voir la section 10.

## 7. Les personnages

1. **Brouillon de la canon** : Michael dépose l'image qu'il a faite.
2. **Canon HD** : générée automatiquement par agrandissement fidèle. Michael la
   compare au brouillon au curseur. Il la valide, la fait refaire (avec l'autre
   outil), ou garde le brouillon tel quel.
3. **Instructions et pack** : Michael écrit ce qu'il veut (angles, plans en
   pied, expressions, lumières, tenues, détails) et lance le pack. Le
   directeur-casting génère les images à partir de la canon validée.
4. **Tri et validation** : Michael garde ou rejette chaque image (avec un
   commentaire si besoin), relance le pack si nécessaire, puis valide la version.

Une version validée est figée : les clips qui l'utilisent en dépendent. Pour
faire évoluer un personnage, on crée une nouvelle version.

## 7 bis. Décors, objets clés et figurants

Avant les visuels des plans, chaque lieu, objet qui compte et personnage secondaire
du clip a une fiche et une image de référence gardée par Michael (onglet Décors).
- Michael peut tout fournir : une fiche, ses images (gardées telles quelles comme
  références), ou demander une proposition réaliste (environ 0,13 $, avec accord).
- Sinon l'agent `decorateur` repère les éléments dans le découpage, écrit les
  fiches, relie chaque plan à son décor (avec son état : « intact », « vide au
  retour »…), à ses objets et à ses figurants, et demande les images de référence.
- Le visuel d'un plan part avec la référence de son décor, de ses objets et de ses
  figurants, et leurs fiches dans le prompt. Il attend que chacun ait une référence
  gardée. Commandes : `riot element list|add|set|link|gen|done`.
  Les images de référence d'un élément passent par l'accord de Michael (payantes) ; les brouillons gratuits attendent aussi son go.

## 8. Ce qu'on a appris

Section à enrichir au fil des clips : une ligne par leçon, avec sa date.

- 22/10/2026 : l'agrandissement d'image avec retouche des visages change
  l'identité du personnage. On le désactive toujours.
- 22/10/2026 : les vidéos sont générées sans son, la musique vient de Suno. Ça
  évite de payer 50 à 100 % de plus. Quand un modèle impose le son, la piste est
  retirée après téléchargement.
- 22/10/2026 : pour un même modèle, le prix va souvent du simple au double selon
  le fournisseur. On compare des offres (modèle + fournisseur), pas des modèles.
- 22/10/2026 : Google a fermé Veo 3.1 sur l'API Gemini. Veo passe par Vertex AI,
  seule voie payable par les crédits de l'essai Google Cloud.
- 23/10/2026 : Kling 3 Standard chez fal.ai sort en 720p. Une sortie en dessous de
  1080p doit être agrandie : son coût entre dans la comparaison.
- 23/10/2026 : le lip-sync Kling (0,014 $/s) remplace Sync Lipsync (0,08 $/s) sur
  les plans de 2 à 10 s.
- 29/10/2026 : Veo (Vertex) refuse la canon v1 de JJ (code 15236754, « personnalité
  connue »), même réduite dans un plan large. Les trois vues de sa planche
  turnaround (face, trois quarts, profil) passent, et l'identité tient. Le
  filtre vise une image précise, pas JJ : une image refusée se remplace par une
  autre de la même version. Un refus à l'entrée ne produit rien.
- 29/10/2026 : un test de fournisseur se fait au plus court et en plus basse
  résolution (2 s, ~420p), ou au plancher du modèle (Veo : 4 s, 720p).

- 30/10/2026 : le découpage initial se cale gratuitement sur le PC : `riot analyse`
  (librosa pour les temps, Whisper small pour les paroles, 4 min pour 2:38). Whisper
  rate parfois le premier couplet quand l'intro est longue : le relancer sur les
  30 premières secondes avec les paroles en amorce.
- 03/11/2026 : FLUX.1 Kontext (Hugging Face) ne lit qu'une image : inutilisable pour combiner un personnage et une tenue (visage changé). Les Spaces FLUX de Hugging Face refusent un côté au-delà de 1024 px. Une feuille de tenue se fait vue par vue (face, trois-quarts, dos), la machine assemble : demandée en une seule planche, les modèles gratuits font des collages coupés.
- 03/11/2026 : Michael choisit le modèle d'image à chaque génération ; le modèle choisi est le seul essayé, une erreur s'affiche s'il échoue (plus de repli silencieux). Recommandations par tâche dans config/models.yaml. Style photo par défaut : réel comme un clip bien filmé, jamais moche (pas de pores visibles).

## 9. Où vivent les choses

| Quoi | Où |
|---|---|
| Ce process | `docs/PROCESS.md` |
| Fournisseurs et modèles | `docs/FOURNISSEURS.md`, `config/models.yaml` |
| Règles de l'orchestrateur | `CLAUDE.md` |
| Consignes de chaque agent | `.claude/agents/*.md` |
| Passages automatiques | `.claude/skills/prod/` (clips), `.claude/skills/casting/` (personnages) |
| Dossier d'un clip | `studio/clips/<clip>/` : `song/`, `dossier/`, `script/`, `storyboard/`, `drafts/`, `finals/`, `montage/` |
| Personnages | `studio/characters/<slug>/v<N>/` |
| Base (statuts, validations, coûts) | `studio/riot.db` |
| Qui est attendu sur un plan (un responsable par statut) | `STATUS_OWNER` dans `riotmachine/db.py`, champ `owner` de chaque plan, « En attente de : … » dans la régie |
| Historique des changements (qui, quand, avant, après) | table `changes`, `riot history …`, pli « Historique des changements » du détail d'un plan |
| Sauvegardes avant chaque migration de la base | `studio/backups/riot-<date>-v<n>.db` (`riot db status` les liste) |
| Vision et exigences du produit | `docs/VISION.md`, `docs/REQUIREMENTS.md` ; une ligne par exigence livrée dans `CHANGELOG.md` |
| Journaux des agents | `studio/logs/` |

### 30/10/2026 : revue de l'application

- Veo 3.1 (Vertex) génère 4, 6 ou 8 s et ne sait pas enchaîner plusieurs plans dans une prise à partir d'une image (seulement en texte seul, « expérimental »). Un plan de moins de 4 s fait payer 4 s : sur Nobody Saw, 41 plans sur 65 sont dans ce cas. Fusionner deux plans courts voisins coûte moins cher. Les modèles qui font plusieurs plans par prise : Seedance 2.x, Kling 3 (multi_prompt), Wan 2.6, Gemini Omni Flash.
- Veo 3.1 GA sur Vertex est annoncé retiré « au plus tôt le 17/11/2026 » ; Google pousse Gemini Omni 1.1 Flash (préversion, jusqu'à 10 s, plans multiples documentés, pas d'audio en entrée).
- Lip-sync sur une voix fournie : rien sur Vertex AI. Voies hors fal : API Kling (lip-sync), sync.so, OmniHuman (BytePlus), Hedra. Seedance 2.0 accepte des pistes audio en référence, mais le calage des lèvres sur une voix chantée fournie n'est pas confirmé : à tester sur 2 s avant de s'y fier.
- Plus de simulation : un fournisseur sans clé refuse la génération au lieu de produire un faux fichier.
- Chaque remarque sur un plan va dans son historique (shot_notes) : le retour de Michael n'est plus écrasé par le contrôleur ou par une erreur.

## Fiche d'un personnage : longueur et forme (31/10/2026)

- **Fiche** (`v<N>/adn.md`) : 300 à 600 mots, six parties courtes sans redite :
  identité, apparence, signes distinctifs, caractère (3 à 5 traits, avec à quoi on
  les voit), façon de bouger, Toujours / Jamais (5 à 8 règles). Les agents la lisent
  en entier et n'en reprennent que ce qui sert le plan. Au-delà de 700 mots, les
  redites et les détails secondaires les brouillent.
- **Résumé visuel** (`v<N>/resume.md`) : 60 à 120 mots en anglais, apparence seule.
  C'est le seul texte envoyé tel quel aux modèles d'image (canon HD, visuels de plan).
- Un comportement qui, sorti de son contexte, donne une image fausse (« montre les
  dents ») se décrit avec sa situation (« pendant le jeu, faux combat »).
- Les images que Michael fait lui-même (feuille de personnage, angles) entrent dans
  le pack telles quelles, sans passage en HD.

## 10. Règles de détail des agents (déplacées de CLAUDE.md)

### Dépenses, agents et mémoire des personnages

- Les agents Claude tournent dans l'abonnement Max : aucun plafond en dollars, aucun accord préalable pour les lancer. On garde le plafond de relances en nombre et le délai maximal d'un passage. Coût et durée sont montrés à titre d'information.
- Une image payante (fal) attend l'accord de Michael : `riot gen image` et `riot character gen` renvoient `pending` avec le coût. C'est normal, l'agent ne relance pas et passe à autre chose. Les brouillons d'image gratuits (modèles `images_gratuites` de `config/models.yaml` : Cloudflare, Hugging Face) attendent aussi son go (`approval.free_without_accord: false`). Les crédits Google servent à la vidéo seulement, jamais à une image. Les vidéos sont accordées à la validation du plan vidéo.
- Tout ce qui est réussi pour un personnage (tests concluants, vidéos d'essai, bonnes images) se range dans `studio/characters/<slug>/v<N>/essais/`, légendé dans `essais/legendes.json`. Les ratés que Michael écarte ne se gardent pas.
- Un refus de génération pour budget du clip : l'agent s'arrête et fait `riot notify`. Jamais de `--force` sans l'accord explicite de Michael.

### Prompt détaillé, modèle choisi, lumière de bloc

- Un plan a trois textes : `script` (les mots de Michael, jamais écrits par un agent, `riot shot set --script` est refusé), `description` (version de production : ses mots puis les compléments du script-doctor ; `prod_outdated: 1` quand Michael a changé son texte depuis) et `detail` (prompt détaillé). Un bloc a de même `brief` (Michael) et `intention` (production). Le storyboard et le prompteur partent du `detail`. Un `detail` réécrit par Michael (`detail_edited: 1`) ne se modifie plus.
- Michael peut choisir le modèle vidéo et le lip-sync d'un plan dans la régie (`route_reason` : « Choisi par Michael »). Le routeur ne le change pas.
- Chaque bloc a un `look` (lumière et étalonnage communs). Le premier visuel validé d'un bloc part en référence des autres visuels du bloc.
- Plus de simulation : un fournisseur sans clé refuse la génération. Si un plan échoue pour cette raison, prévenir Michael, ne pas contourner.
- Chaque remarque (retour de Michael, refus du contrôleur, erreur machine, tri de l'orchestrateur) s'ajoute à l'`historique` du plan sans effacer les précédentes. Après `prompteur` ou `routeur`, le plan repasse par la validation du plan vidéo (`riot shot submit`).

### Champs français dans les prompts anglais

Quand une fiche (décor, objet, tenue, personnage) n'a qu'une description française, l'agent écrit une fois sa version anglaise dans le champ prévu ; la machine ne traduit jamais. Un plan dont l'action n'a pas de version anglaise reçoit `action_en` (écrit par le prompteur).

### La CLI `riot` (aide-mémoire complet)

```
riot clip brief <clip>                # contexte compact (texte) : DA, casting, plans qui attendent un agent
riot clip show <clip> [--full]        # état complet (JSON) : blocs, plans, fichiers, retours, needs_agent
riot shot show <id>                   # un plan + ADN et références des personnages castés
riot shot set <id> --detail ... --image-prompt ... --video-prompt ... --negative-prompt ... --framing ... --motion ...
riot block look <clip> <num> "<lumière et étalonnage>"
riot scenario show|propose <clip> [fichier.json]   # agent scénariste
riot shots import <clip> <fichier.json>   # découpage en blocs ; chaque plan et bloc garde son id ; un champ absent est conservé
riot shot restore <id>                # remet dans le découpage un plan retiré
riot providers | riot rodage [--model <clé>] | riot model [<clé>]
riot route <id> --apply [--model <clé>] [--why "<raison>"] [--tier …] [--keep-tier]
riot shot submit <id>                 # présente le plan vidéo à Michael
riot gen image <id>                   # visuel draft (les autres générations sont automatiques)
riot qc pass|fail|frames <id> [--note ...]
riot review list --clip <clip> | riot review handle <id> --route <route> --note ...
riot shot retry <id>
riot clip stage <clip> <étape>        # script | decoupage_review | production | done
riot notify "<message>"
riot cost <clip> | riot events --clip <clip>
riot history shot|block|clip|character|version|element <id>
riot character show <slug> | riot character gen <slug> ... | riot character pack-done <slug> --version N
```

### Où sont les choses

- `studio/characters/<slug>/` : référentiel. `v<N>/` = une version (canon.*, adn.md, silhouette.md, turnaround/, fullbody/, expressions/, lighting/, details/), `looks/<look>/` = tenues et styles, `brief-v*.md` = briefs de casting.
- `studio/clips/<clip>/` : `song/`, `dossier/` (chaque document a une version `.txt`), `script/` (paroles.md, notes.md, shots.json), `storyboard/` (draft et `-hd`), `drafts/`, `finals/`, `montage/`, `work/`.
- `config/models.yaml` : modèles, prix, règles de routage, guides de prompt. `studio/groups/` : compositions de groupes.

## 11. Faire évoluer la machine (pas la production)

`docs/VISION.md` et `docs/REQUIREMENTS.md` font foi sur le produit (R-G1). Une fonctionnalité se code seulement si elle correspond à une exigence ; une idée nouvelle s'écrit d'abord dans `REQUIREMENTS.md`. Méthode (R-G5) : lot par lot, plan proposé à Michael avant de coder, puis pour chaque exigence un test nommé `test_r_<id>_…` dans `tests/test_requirements.py`, le code, une ligne dans `CHANGELOG.md`, la mise à jour de `PROCESS.md`, de `CLAUDE.md` et des consignes d'agents si le process change. `pytest` doit être vert avant chaque commit : le hook `deploy/hooks/pre-commit` le garantit (`bash deploy/install-hooks.sh` après un clone). Les messages de commit citent les identifiants d'exigence.
