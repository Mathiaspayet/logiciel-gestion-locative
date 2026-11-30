# Instructions projet — pour Claude Code

**L'utilisateur (Mathias) débute en code : répondre en français, de façon
didactique (expliquer les termes techniques simplement), et demander
confirmation avant toute action irréversible.**

## Le projet
Application Django de gestion locative (immeubles, baux, tarifications,
charges, crédits, fiscalité, documents PDF). Interface unique : `/app/`
(l'admin Django a été supprimée). Connecteur Claude (MCP) : `/mcp`, voir
`docs/MCP.md`.

## Déploiement
- Push sur `master` → GitHub Actions : tests, puis image
  `ghcr.io/mathiaspayet/logiciel-gestion-locative:latest` → **Watchtower**
  (le seul du NAS, installé par ce projet) la déploie en ~5 min.
- NAS Synology, **sans SSH** : toute commande passe par le **Planificateur de
  tâches** (utilisateur root). Le compose est dans
  `/volume1/docker/gestion-locative/docker-compose.yml` ; un changement de
  compose demande `docker compose up -d` lancé par une tâche planifiée.
- Ports déjà pris sur le NAS : 8000 (ce projet), 8010, 8020, 8080, 8081, 8095,
  8100, 3001, 8930.

## Règles
- **Dépôt public : aucune donnée personnelle dans le code, les tests ou la doc**
  (noms de locataires, adresses, e-mails, chemins réels du NAS…). Les données
  vivent dans la base SQLite du NAS ; les réglages de préférence dans la base
  (page Réglages) plutôt que dans le `.env`.
- Toujours lancer les tests avant de pousser :
  `cd gestion_locative && python manage.py test core`
- Toute modification de `models.py` demande une migration.
- Archives du NAS : n'y accéder que par `core/archives.py` (lecture partout,
  écriture seulement dans `Immeuble.dossier_archives`, nouveaux fichiers
  uniquement, jamais d'écrasement ni de suppression).
- Nouvel outil MCP : dans `core/mcp_outils.py`, avec ses tests (`McpOutilsTests`).
