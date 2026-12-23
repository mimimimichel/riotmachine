---
name: casting
description: Crée ou fait évoluer un personnage et son pack de référence photoréaliste (canon, angles, silhouette, expressions, lumières). Lancé par le worker quand Michael demande un pack dans la régie, ou à la main avec /casting <personnage>.
argument-hint: <slug-du-personnage>
---

Travail de casting sur **$ARGUMENTS**.

Le parcours se fait dans la régie (onglet Personnages) :
1. Michael dépose le brouillon de la canon ; la canon HD est générée
   automatiquement (agrandissement fidèle) ; il la compare au brouillon et la valide.
2. Michael écrit ses **instructions** pour le pack et clique « Lancer le pack ».
3. Toi : tu fais générer le pack, puis Michael trie et valide la version.

## La canon (si `canon_status` vaut `requested`)

Délègue à l'agent `directeur-casting` l'**étape suivante** de la canon (tête, ou corps en
pied à partir de la tête choisie), selon sa section « La canon, toujours en deux
images ». Il dépose deux candidates, puis `riot character canon-wait`. Arrête-toi :
Michael choisit dans la régie.

## Le pack (si `pack_status` vaut `requested`)

1. `riot character show $ARGUMENTS` : repère la version brouillon dont
   `pack_status` vaut `requested`. Lis ses `instructions` (aussi dans
   `studio/characters/$ARGUMENTS/v<N>/instructions.md`), les images déjà gardées
   ou rejetées et leurs `comment` (les raisons des rejets de Michael).
2. Délègue à l'agent `directeur-casting` (outil Agent) : ADN de la version si
   absent, puis une commande `riot character gen` par image demandée dans les
   instructions, en passant la canon validée en référence. Il ne refait pas une
   image déjà gardée ; il tient compte des commentaires des images rejetées.
3. Termine par `riot character pack-done $ARGUMENTS --version <N>`, même si une
   partie des images a échoué (dis-le dans ton résumé).
4. Si les instructions sont ambiguës sur un trait d'identité, ne tranche pas :
   génère ce qui est clair, puis `riot notify` la question à Michael.

À la main (`/casting <slug>` dans Claude Code), sans pack demandé : fais le point
avec Michael sur l'étape où en est le personnage et dis-lui quoi faire dans la régie.

## Accord de Michael avant une image payante

Un brouillon gratuit (Cloudflare, Hugging Face) attend aussi son go. Une image payante
n'est pas générée directement : `riot character gen` enregistre une demande de dépense
(réponse `"status": "pending"`, avec le coût estimé). Michael l'accorde dans la régie, puis le
worker lance l'image. C'est normal : écris toutes les demandes du pack, puis termine par
`riot character pack-done`. Ne relance pas une demande en attente et passe à autre chose ; une
demande refusée ne se repropose qu'avec un prompt changé. Les crédits Google servent à la vidéo
seulement, jamais à une image. Les agents Claude n'ont aucun plafond en dollars.

Tout ce qui est réussi pour un personnage hors du pack (tests concluants, vidéos
d'essai, bonnes images) se range dans `studio/characters/<slug>/v<N>/essais/`, avec
sa légende dans `essais/legendes.json`. Les ratés que Michael écarte ne se gardent pas.
