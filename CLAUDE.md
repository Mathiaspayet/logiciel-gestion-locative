# Instructions projet — pour Claude Code

**L'utilisateur (Mathias) débute en code : répondre en français, de façon
didactique (expliquer les termes techniques simplement), et demander
confirmation avant toute action irréversible.**

**Fusion des PR (consigne du 01/12/2026) :** Mathias autorise la fusion
systématique des PR ouvertes par Claude dans ce dépôt, dès que les tests GitHub
sont verts et qu'il n'y a pas de conflit (pas besoin de redemander). Toujours
lui dire ensuite ce qui a été fusionné et ce qu'il doit faire de son côté.
Les autres actions irréversibles (données réelles, NAS…) demandent toujours
confirmation.

## Le projet
Application Django de gestion locative (immeubles, baux, tarifications,
charges, crédits, fiscalité, documents PDF). Interface unique : `/app/`
(l'admin Django a été supprimée). Connecteur Claude (MCP) : `/mcp`, voir
`docs/MCP.md`.

## Déploiement
- Push sur `master` → GitHub Actions : tests, puis image
  `ghcr.io/mathiaspayet/logiciel-gestion-locative:latest` → **Watchtower**
  la déploie en ~5 min. Sur le NAS, Watchtower tourne dans **son propre projet
  compose** (pas dans celui-ci) : ne jamais relancer tout le fichier compose de
  ce projet, seulement le service `gestion-locative`.
- NAS Synology, **sans SSH** : toute commande passe par le **Planificateur de
  tâches** (utilisateur root). Sur le NAS, le fichier compose s'appelle
  `/volume1/docker/gestion-locative/docker-compose.synology.yml`. Commande
  éprouvée (voir docs/MCP.md, avec ses vérifications préalables) :
  `docker compose -p gestion-locative -f docker-compose.synology.yml up -d gestion-locative`
  (`-p` garde le même volume de base de données). Un simple redémarrage ne
  suffit pas pour un nouveau dossier partagé : le conteneur doit être recréé.
- La vraie base est dans le volume Docker `gestion-locative_gestion-db`
  (`/app/data`) ; le `db.sqlite3` du dossier du projet sur le NAS est une
  ancienne copie, non utilisée.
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
  uniquement, jamais d'écrasement ni de suppression), rangés dans
  `<dossier>/<AAAA>/<Type>/` (`TYPES_ARCHIVE` ; année = date du document ; type
  déduit par `core/rangement.py` ou forcé par `type_archive`). Seule exception au
  « jamais déplacer » : la commande `ranger_archives` (fichiers à plat du dossier
  d'un bien, aperçu par défaut, `--apply` lancé par Mathias, rien supprimé).
- Nouvel outil MCP : dans `core/mcp_outils.py`, avec ses tests (`McpOutilsTests`).
  Un nouveau type de fiche modifiable par Claude s'ajoute dans
  `core/mcp_donnees.py` (registre `TYPES`, relié au formulaire de l'interface).
- Tâches à heure fixe : dans le **planificateur de l'application**
  (`core/planificateur.py`, processus lancé par `docker-entrypoint.sh`), réglées
  depuis la page Réglages (modèle `Reglages`), plutôt que dans le Planificateur
  de tâches du NAS.
- E-mails (`core/envois.py`) : envoyés depuis le Gmail réglé dans Réglages ; le
  mot de passe d'application est chiffré avec la clé secrète, jamais en clair ni
  dans le `.env`. Tout envoi passe par `envois.envoyer()` (journal EnvoiEmail).
- Chrome du NAS (`core/chrome.py`, projet `veille_chrome_nas`) : ses
  téléchargements sont montés en lecture seule ; l'application n'écrit que dans
  le dossier « à déposer », et n'y remplace que ses dossiers `AAAA-Tn`.
- Documents PDF d'un bail (quittance, avis, régularisation, révision, solde) :
  les fabriquer par `documents.produire_document()` puis en garder une copie
  par `documents.conserver()` (liste « Documents générés », modèle
  `DocumentGenere`, regénérable). Les tests n'écrivent jamais dans `media/` du
  projet (dossier temporaire, `setUpModule` de `core/tests.py`).
- **Calculs d'argent** : tout calcul nouveau ou modifié (quittance, provision,
  régularisation, eau, TVA, crédit, solde...) doit avoir (1) un cas calculé À LA
  MAIN dans `core/tests.py` (le calcul écrit en commentaire) et (2) son
  contrôle indépendant dans `core/tests_controle.py`, qui refait le calcul jour
  par jour en fractions exactes et le compare à l'application sur des
  situations tirées au hasard. Avant de pousser un tel changement :
  `CONTROLE_ITERATIONS=1500 python manage.py test core.tests_controle`.
  Principes : périodes de paiement comptées depuis le mois d'entrée
  (`BailCalculator.debut_periode_paiement`), un seul arrondi par période (somme
  exacte puis division), provisions = montants des quittances, eau en fractions
  exactes (`core/eau.py`). Le serveur et les tests GitHub tournent en
  Python 3.11.
- Crédits : l'échéancier vient de `CreditGenerator.generer_echeancier()` (seule
  source ; mensualité imposée, recalages `RecalageCredit` validés par lui, erreur
  `ErreurEcheancier`), enregistré par `creer_echeances_en_base()` (payées
  conservées) après tout changement de crédit ou de recalage. Intérêts d'une
  année : `RentabiliteCalculator.interets_du_credit()` (attestation
  `InteretsReelsCredit` si saisie, sinon échéancier).
- Copropriété (`core/copropriete.py`) : un relevé du syndic (`ReleveCopropriete`)
  tient à jour ses fiches (dépense locative, charge non récupérable, fonds de
  travaux) ; elles ne se modifient que par le relevé. Biens d'un propriétaire
  « non suivi par le comptable » : exclus du point trimestriel (`comptable.py`).
- Sauvegardes (`core/sauvegardes.py`) : dossier `/sauvegardes` réservé à
  l'application, qui n'y supprime que ses propres fichiers
  `gestion_locative_*.tar.gz`. Sauvegarde allégée (réglage
  `sauvegarde_allegee`) : un fichier de media identique (SHA-256) à un fichier
  du dossier d'archives d'un bien n'est pas recopié, mais listé dans
  `justificatifs_dans_les_archives.json` ; `restaurer_justificatifs` le remet
  (vérifié, sans jamais écraser). Justificatifs des formulaires copiés dans les
  archives du bien par `core/justificatifs.py` (anciens : `archiver_justificatifs`).
