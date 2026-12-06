# Connecter Claude à la gestion locative (serveur MCP)

L'application contient un **serveur MCP** : une porte d'entrée qui permet à Claude
(sur le web, l'ordinateur ou le téléphone) de **consulter** vos biens, baux et
finances, de **préparer** des documents (quittances, avis d'échéance,
régularisations, courriers de révision), de **classer les factures** que vous
photographiez avec votre téléphone, et de **ranger** tout cela dans vos archives
du NAS.

Même fonctionnement que le connecteur de l'appli Menus famille. Rien à payer en
plus : Claude utilise votre abonnement habituel.

## Ce qu'il faut avant

- L'application est accessible en **HTTPS depuis Internet** (proxy inversé du NAS).
  Claude se connecte depuis les serveurs d'Anthropic, pas depuis votre maison.
- Un compte dans l'application (celui avec lequel vous vous connectez à `/app/`).

Dans la suite, `https://gestion.exemple.synology.me` est à remplacer par l'adresse
de votre application. L'adresse exacte du connecteur est affichée dans
**Réglages** (menu de gauche).

## Ajouter le connecteur dans Claude (une fois)

1. Sur [claude.ai](https://claude.ai), ouvrez **Personnaliser → Connecteurs**
   (lien direct : <https://claude.ai/customize/connectors>).
2. Cliquez sur **Ajouter**, puis **Ajouter un connecteur personnalisé**.
3. Nom : `Gestion locative`. URL du serveur MCP :
   `https://gestion.exemple.synology.me/mcp` (avec `/mcp` à la fin). **Continuer**.
4. Pour l'authentification, **gardez les options marquées « Détecté »**, puis **Ajouter**.
5. Cliquez sur **Connecter** : la page de connexion de l'application s'ouvre.
   Connectez-vous avec votre compte habituel, puis cliquez sur **Autoriser**.
6. C'est prêt. Le connecteur est aussi disponible dans l'appli Claude du téléphone.

## Exemples de demandes

- « Qu'est-ce qui demande mon attention dans la gestion locative ? »
- « Prépare la quittance de mars pour l'appartement A1 et range-la dans les archives. »
- « Calcule la régularisation de charges 2025 du bail de l'appartement A2, sans l'enregistrer. »
- « L'IRL du 3e trimestre est à 147,20 : prépare les courriers de révision. »
- « Montre-moi les dossiers des archives, on va choisir celui de chaque bien. »
- « Traite mes factures. » (après les avoir photographiées dans la page Factures)
- « Vérifie mon relevé de novembre. » (après l'avoir déposé dans la page Factures)
- « Envoie la quittance de novembre à la locataire de l'appartement A1. »
- « Active la quittance automatique pour tous les baux en cours. »
- « Prépare le point TVA du trimestre pour le comptable. »
- « Récupère ma facture EDF de novembre dans le Chrome du NAS et traite-la. »
- « Dépose les justificatifs du 3e trimestre sur le portail du comptable. »
- « Crée une clé de répartition « Eau froide » au tantième pour la résidence, avec 120 pour A1 et 80 pour A2. »
- « Le locataire de A2 part le 31 janvier : mets la date de fin sur son bail. »

## Ce que Claude peut faire (outils)

| Outil | Rôle |
|---|---|
| `lire_patrimoine` | vue d'ensemble : immeubles, locaux, baux en cours, loyers, identifiants |
| `lire_immeuble` | un immeuble : indicateurs, tous les baux, crédits, clés de répartition |
| `lire_bail` | un bail : occupants (e-mail, téléphone), tarifications, régularisations |
| `lire_finances` | dépenses, charges fiscales et bilan fiscal d'une année |
| `lire_charges` | charges d'une année : totaux par clé, non réparti, part de chaque local (comme l'onglet Charges) |
| `lire_eau` | eau d'une année : prix réel du m³ (d'après les factures), part de chaque local, reste du compteur général, alertes |
| `lire_copropriete` | bien en copropriété : relevés du syndic d'une année, part locative, fonds de travaux, aide à la déclaration 2044 (lignes 229 et 230) |
| `classer_releve_copropriete` | enregistrer un appel de fonds ou le solde annuel du syndic (lu sur une pièce reçue), l'archiver |
| `lister_alertes` | tarifs manquants, révisions possibles, locataires sans e-mail… |
| `preparer_document` | quittance, avis d'échéance, régularisation, courrier de révision (PDF) |
| `explorer_archives` | parcourir les dossiers des archives du NAS (lecture seule), y compris par bien, année et type |
| `apercu_rangement_archives` | aperçu du rangement des anciens fichiers posés à plat (lecture seule, rien n'est déplacé) |
| `definir_dossier_archives` | choisir le dossier où les documents d'un bien peuvent être rangés |
| `lister_pieces_a_traiter` | factures envoyées depuis le téléphone, mémoire des fournisseurs, biens et clés |
| `lire_piece` | regarder une facture (image de la photo ; texte et pages d'un PDF) |
| `classer_facture` | enregistrer la facture (dépense à répartir et/ou charge déductible), l'archiver, retenir le fournisseur |
| `ignorer_piece` | mettre de côté une pièce (doublon, document sans rapport) |
| `memoriser_fournisseur` | corriger la mémoire d'un fournisseur (bien, n° de contrat, habitudes) |
| `operations_attendues` | loyers, régularisations, échéances de crédit et dépenses attendus sur une période |
| `classer_document` | marquer un document traité (relevé, courrier…) avec un résumé, et l'archiver si besoin |
| `envoyer_quittance` | envoyer tout de suite une quittance par e-mail au locataire (après votre accord) |
| `regler_quittance_automatique` | cocher ou décocher la quittance automatique d'un bail |
| `lister_envois` | journal des e-mails envoyés, réglages d'envoi, prochains envois |
| `preparer_point_comptable` | documents du trimestre, loyers soumis à TVA, nouveaux loyers, ZIP à déposer, brouillon d'e-mail |
| `noter_point_comptable` | noter le point du trimestre comme envoyé (arrête le rappel) |
| `lister_telechargements_chrome` | fichiers récemment téléchargés dans le Chrome du NAS |
| `importer_telechargements_chrome` | les faire entrer dans les factures reçues |
| `preparer_depot_comptable` | préparer les justificatifs du trimestre à déposer avec le Chrome du NAS |
| `decrire_donnees` | types de fiches modifiables et leurs champs (choix possibles, références) |
| `lister_objets` | lister les fiches d'un type, avec filtres (ex. quote-parts d'une clé) |
| `enregistrer_objet` | créer ou modifier une fiche (mêmes contrôles que l'application) |
| `supprimer_objet` | supprimer une fiche, en deux temps (aperçu de ce qui disparaît, puis confirmation) |

Dans Claude, chaque outil peut être réglé sur *Toujours autoriser*, *Demander* ou
*Bloqué* (page du connecteur → permissions des outils). Conseil : laissez
`definir_dossier_archives` et `supprimer_objet` sur *Demander*.

Les quatre derniers outils donnent accès à **presque toutes les fiches** :
propriétaires, immeubles, locaux, baux, tarifications, occupants, clés de
répartition et quote-parts, dépenses, consommations, ajustements,
régularisations, crédits (l'échéancier est recalculé quand les conditions
changent) et leurs échéances, recalages de crédit, intérêts réels d'une année,
estimations, charges fiscales, amortissements,
vacances, relevés de copropriété. Ils passent par les **mêmes formulaires que l'application** : mêmes
champs, mêmes contrôles (dates, pas de chevauchement de loyers, clé du bon
immeuble…). Le « parent » d'une fiche (l'immeuble d'un local, le bail d'une
tarification…) ne change pas après sa création. Les justificatifs (fichiers)
arrivent par la page Factures. Les réglages (e-mails, sauvegardes) restent dans
la page Réglages.

`preparer_document` renvoie un **lien de téléchargement** (valable 7 jours) : il
faut être connecté à l'application pour l'ouvrir. Le lien refabrique le document à
la demande et n'enregistre jamais rien. Une régularisation n'est ajoutée à
l'historique du bail que si vous le demandez explicitement à Claude.
Une copie du PDF est aussi gardée dans la liste **Documents générés** du bail
(onglet Documents), avec ceux faits depuis l'application et les quittances
envoyées par e-mail : on peut l'y ouvrir, la **regénérer** avec les données du
moment (après une correction) ou la supprimer. Le même document refait remplace
l'ancienne copie. Pour un simple calcul de vérification, Claude passe
`conserver=false`.

## Crédits recalés sur les chiffres de la banque

L'échéancier d'un crédit est calculé d'après le contrat. Pour le caler sur la
banque (page du crédit, ou Claude avec les types ci-dessous) :

- **Mensualité imposée** (`mensualite_imposee` sur le crédit, facultatif) : la
  mensualité hors assurance exacte de la banque, utilisée dès la 1re échéance à
  la place de la mensualité calculée (souvent à quelques centimes près).
- **Recalage** (`recalage_credit`, plusieurs par crédit amortissable) : à la
  date **exacte** d'une échéance, le capital restant dû est remplacé par celui de
  la banque, et la mensualité aussi si elle est donnée. Ensuite : intérêts =
  restant dû × taux / 12 arrondi au centime, capital = mensualité − intérêts,
  jusqu'à un restant dû nul (dernière échéance ajustée, avant ou après la date
  prévue). Avant le premier recalage, rien ne change. L'échéancier est recalculé
  à chaque ajout, modification ou suppression ; les échéances cochées « payée »
  le restent. La page du crédit montre l'**écart** (banque − calcul) de chaque
  recalage ; Claude le lit dans la fiche (`ecart`). Une date qui n'est pas une
  échéance est refusée (le message donne l'échéance la plus proche).
- **Intérêts réels d'une année** (`interets_reels_credit`) : le montant de
  l'attestation fiscale de la banque. Pour ce crédit et cette année, il remplace
  les intérêts calculés dans le bilan fiscal et le récapitulatif 2044
  (l'assurance reste celle de l'échéancier) ; le bilan le signale
  (« attestation », `source_interets` dans `lire_finances`).
- Les échéances (`echeance_credit`) donnent leurs `interets` et leur
  `capital_rembourse` ; filtre possible par `date_echeance` ou `numero_echeance`.

## Eau au compteur réel

Pour une clé au mode « consommation » (ex. « Eau »), le prix du m³ vient des
factures dès qu'elles portent leurs m³ :

1. Chaque facture d'eau est une dépense de cette clé avec sa **période**
   (début, fin), son **montant TTC total** (abonnement compris) et le
   **volume en m³** du compteur général (champ « Volume facturé »). Claude le
   fait avec `classer_facture` (paramètre `volume_m3`).
2. Les relevés des sous-compteurs (onglet **Eau & compteurs** de l'immeuble,
   bouton « + Relevé », pré-rempli avec le relevé précédent) peuvent être faits
   à n'importe quelle date : la consommation est étalée jour par jour entre
   deux relevés, et estimée (signalée) après le dernier.
3. Prix réel = montant ÷ m³ des factures, jour par jour sur l'année.
   **Reste** = compteur général − sous-compteurs : facturé au « local qui paie
   le reste » de la clé (bouton « Réglages » de la clé).
4. La régularisation d'un bail compte les m³ du local (et le reste pour le
   local qui le paie) au prix réel de la période. Une clé sans facture avec m³
   garde l'ancien prix fixe.

## Biens en copropriété

Pour un appartement ou un local dans une copropriété, les dépenses passent par
le **syndic** : on enregistre les lignes de son compte (onglet **Charges** du
bien, section « Copropriété », ou par Claude avec `classer_releve_copropriete`
à partir de l'appel de fonds reçu) :

1. **Appel de provisions** (en général chaque trimestre) : montant total,
   dont la **part locative** (colonne « Locatif » ou « Ch. locatives » du
   syndic) et le **fonds de travaux** (loi Alur).
2. **Solde de l'exercice** (une fois par an, à l'approbation des comptes) :
   montant du solde (négatif s'il est en votre faveur) et **total locatif réel**
   de l'exercice (décompte annuel du syndic).

L'application découpe chaque ligne : la part locative devient une dépense à
répartir (elle entre dans la régularisation des charges du locataire), le fonds
de travaux est suivi à part (non déduit), le reste est une charge non
récupérable. Le solde ajuste la part locative au **total réel** de l'exercice :
après le solde, le locataire paie exactement le locatif réel. Sans ce total, la
part du solde est estimée (signalé). Une régularisation faite avant le solde du
syndic est signalée comme provisoire : la regénérer à sa réception.

Un bien d'un seul local reçoit automatiquement une clé « Charges de
copropriété » (100 % pour ce local).

**Déclaration 2044** (revenus fonciers au réel) : la section affiche l'aide au
calcul de l'année — ligne 229 (provisions payées au syndic dans l'année, hors
fonds de travaux) et ligne 230 (régularisation des provisions déduites l'année
précédente : charges récupérables réelles + excédent remboursé). À vérifier avec
la notice de l'année.

**Biens hors comptable** : un propriétaire dont la case « Suivi par le
comptable » est décochée (fiche du propriétaire) n'apparaît pas dans le point
trimestriel au comptable.

## Factures photographiées

1. Sur le téléphone, ouvrez l'application → **Factures** (menu de gauche).
   **Prendre une photo** ouvre l'appareil photo ; **Choisir des fichiers** prend
   des photos ou des PDF déjà enregistrés (plusieurs à la fois). Une note
   facultative aide Claude (« chaudière du 2e »). Un même fichier envoyé deux
   fois n'est gardé qu'une fois.
2. Dans Claude : **« Traite mes factures »**. Pour chaque facture, Claude la
   regarde, reconnaît le fournisseur, la date, le montant et le bien, puis :
   - fournisseur **déjà connu** et facture semblable aux précédentes : il la
     classe comme d'habitude et vous le dit ;
   - **nouveau** fournisseur ou doute : il vous propose le classement et attend
     votre accord.
3. Classer une facture, c'est :
   - l'enregistrer comme **dépense à répartir** entre les locataires (avec sa clé
     de répartition : elle comptera dans les régularisations de charges), et/ou
     comme **charge déductible** (bilan fiscal) ; la facture devient le
     justificatif, visible dans la fiche de l'immeuble ;
   - en ranger une **copie** dans le dossier d'archives du bien, sous l'année et
     le type de la facture (`2026/Énergie/`), nommée
     « 2026-11-20 EDF - Électricité parties communes - 87,30 €.jpg » ;
   - **retenir le fournisseur** (bien, n° de client ou de contrat, clé, type de
     charge) pour classer seul ses prochaines factures.

Garde-fous : une dépense ou charge identique déjà enregistrée bloque le
classement (Claude vous demande si c'est bien une autre facture) ; si la copie ne
peut pas être archivée (pas de dossier choisi pour le bien), rien n'est
enregistré. La page **Factures** montre ce qui attend, ce qui a été fait (avec
la copie archivée) et ce que Claude a retenu de chaque fournisseur.

## Vérifier un relevé bancaire

1. Téléchargez le relevé sur le site de la banque : en **CSV** (export
   « tableur », le plus fiable) ou en PDF. Déposez-le dans la page **Factures**
   (« Choisir des fichiers »).
2. Dans Claude : **« Vérifie mon relevé »**. Claude lit le relevé, demande à
   l'application ce qui devait y figurer sur la période (`operations_attendues`) :
   - **crédits** : chaque loyer dû, charges comprises, au prorata en cas d'entrée,
     de sortie ou de révision, avec le nom des locataires pour reconnaître les
     virements ; les régularisations de charges non marquées payées ;
   - **débits** : les échéances de crédit et les dépenses enregistrées ;

   puis vous dit ce qui est **reçu**, ce qui **manque**, les **écarts** de
   montant et les opérations qu'il ne reconnaît pas. Un loyer peut arriver en
   deux virements (part CAF + locataire) ou sur le relevé voisin : Claude en tient
   compte.
3. C'est une vérification : **rien n'est modifié** dans l'application. Claude
   marque ensuite le relevé comme traité, avec le résumé du constat
   (`classer_document`), et en range une copie dans le dossier d'un bien si vous
   le souhaitez.

## E-mails : quittances automatiques et rappels

L'application envoie elle-même des e-mails **depuis votre Gmail**, même quand
vous ne parlez pas à Claude (planificateur intégré) :

- **Quittances automatiques** : pour chaque bail dont la case « Quittance
  automatique par e-mail » est cochée (fiche du bail → Modifier, ou demande à
  Claude), la quittance de la période en cours part le **jour choisi du mois**
  (le 5 par défaut), au(x) locataire(s), avec une **copie cachée** pour vous, et
  une copie PDF dans le dossier d'archives du bien. Jamais deux fois la même
  période ; si le NAS était éteint, l'envoi est rattrapé dans les 10 jours. Le
  montant est au prorata en cas d'entrée, de sortie ou de révision.
- **Rappels** : chaque semaine (le lundi par défaut), un récapitulatif des
  points à traiter (révision de loyer possible, régularisation annuelle à faire,
  fin de bail proche, factures en attente, sauvegarde en panne, e-mail non
  parti…), seulement s'il y en a.

Réglage (une fois), page **Réglages → E-mails** :

1. La validation en deux étapes doit être active sur le compte Google.
2. Sur <https://myaccount.google.com/apppasswords>, créez un mot de passe
   d'application nommé « Gestion locative » : Google affiche 16 lettres.
3. Dans Réglages, indiquez l'adresse Gmail, votre nom (signature), collez les
   16 lettres, **Enregistrer**, puis **Envoyer un e-mail de test**.

Le mot de passe est enregistré **chiffré** avec la clé secrète de l'application
(`DJANGO_SECRET_KEY` du `.env`) : les sauvegardes de la base ne permettent pas de
le lire. Il ne sert qu'à envoyer des e-mails et se révoque à tout moment sur la
même page Google. Chaque envoi, réussi ou non, est visible dans « Derniers
envois » ; un échec est réessayé (3 fois au plus) et signalé dans les alertes.

## Point trimestriel au comptable (TVA)

1. Au début de chaque trimestre, le récapitulatif hebdomadaire (et Claude)
   rappelle d'envoyer le point du trimestre précédent.
2. Dans Claude : **« Prépare le point TVA du 3e trimestre »**. Claude rassemble :
   les factures classées (avec la mention **payée par compte perso** si c'est le
   cas), les relevés et autres documents, les dépenses saisies à la main, les
   loyers soumis à TVA, les nouveaux loyers et les régularisations.
3. Il donne un **lien vers un ZIP** de tous les justificatifs et des avis
   d'échéance (connexion à l'application nécessaire) : à déposer sur le portail
   du cabinet comptable.
4. Il montre le **brouillon de l'e-mail** (même forme que d'habitude), l'ajuste
   avec vous, puis le crée comme **brouillon dans votre Gmail** (connecteur
   Gmail). Vous le relisez et l'envoyez vous-même : Claude ne l'envoie jamais.
5. Dites-lui « c'est envoyé » : le rappel s'arrête jusqu'au trimestre suivant.

L'adresse du comptable se règle dans **Réglages → E-mails** (elle reste dans la
base de l'application). Une facture payée depuis le compte personnel se signale
au classement (Claude le demande en cas de doute et retient l'habitude du
fournisseur) ou dans le formulaire de la dépense.

## Chrome du NAS : factures en ligne et dépôt chez le comptable

Avec le connecteur **Chrome du NAS** (projet `veille_chrome_nas`), Claude pilote
un Chrome qui tourne sur le NAS et dans lequel **vous vous êtes connecté
vous-même** (banque, fournisseur d'énergie, portail du comptable). Les deux
applications se partagent deux dossiers :

- `donnees/chrome/Downloads` du projet Chrome : les **téléchargements** de
  Chrome (les PDF y sont toujours enregistrés). L'application les lit, en
  **lecture seule**, et fait entrer ceux que Claude choisit dans la page
  Factures (`lister_telechargements_chrome`, `importer_telechargements_chrome`).
  Ensuite, comme d'habitude : « traite mes factures », « vérifie mon relevé ».
- `donnees/a-deposer` du projet Chrome : l'application y prépare les
  justificatifs d'un trimestre (`preparer_depot_comptable`), que Claude dépose
  sur le portail du comptable avec le Chrome du NAS. **Vous vérifiez et validez
  l'envoi** vous-même. L'application n'y remplace que ses propres dossiers
  « AAAA-Tn ».

Aucun mot de passe de site n'est enregistré, et Claude ne valide jamais un
paiement ni un envoi à votre place.

### Installation (une fois)

1. Mettre à jour le projet Chrome (tâche « Mettre à jour le projet » de
   `veille_chrome_nas`) : il crée les deux dossiers et range les
   téléchargements. Dans le Chrome du NAS, ouvrir `chrome://policy`, cliquer
   sur **Recharger les règles** et vérifier que `DownloadDirectory` apparaît.
2. Dans le fichier compose de la gestion locative, sous les autres dossiers
   partagés, ajouter (guillemets compris) :

   ```yaml
         - "/volume1/docker/veille_chrome_nas/donnees/chrome/Downloads:/chrome/telechargements:ro"
         - "/volume1/docker/veille_chrome_nas/donnees/a-deposer:/chrome/a-deposer"
   ```

3. Relancer la tâche « Gestion locative – Appliquer les réglages » avec
   `CHROME="/volume1/docker/veille_chrome_nas/donnees"` dans son script (voir
   plus haut) : il vérifie que les deux dossiers existent avant de recréer le
   conteneur.
4. Dans le Chrome du NAS, se connecter une fois à la banque, au fournisseur
   d'énergie et au portail du comptable : Chrome garde les connexions.

## Archives du NAS : ce que l'application a le droit de faire

Le dossier de vos biens est **partagé avec l'application** (voir l'installation
ci-dessous). Les règles sont dans le code (`gestion_locative/core/archives.py`) :

- **Lecture** : partout dans ce dossier, pour le parcourir.
- **Écriture** : uniquement dans le **dossier choisi pour chaque bien**
  (fiche de l'immeuble → *Modifier*, ou avec Claude), et uniquement des
  **nouveaux fichiers**, rangés par année puis par type (ci-dessous). Jamais
  d'écrasement : si un fichier du même nom existe, le nouveau reçoit un suffixe
  « -2 » ; s'il a exactement le même contenu, il n'est pas recopié. Jamais de
  déplacement ni de suppression (seule exception : la commande de rangement des
  anciens fichiers, lancée par vous, qui déplace sans rien supprimer).
- Impossible de sortir du dossier partagé (« .. », liens symboliques…).
- Un bien sans dossier choisi : rien ne peut y être enregistré.

### Rangement par année et par type

Chaque document va dans `<dossier du bien>/<AAAA>/<Type>/<nom du fichier>`, par
exemple `Bien A/Archives/2026/Énergie/2026-11-27 EDF - Electricite - 87,30 €.pdf`.
Les sous-dossiers sont créés au besoin (un dossier « énergie » déjà créé à la
main est réutilisé).

- **Année** : date du document (date de la facture, de l'appel du syndic, fin
  d'un relevé, début de la période d'une quittance, fin de la période d'une
  régularisation, date d'application d'une révision). Un relevé bancaire va avec
  l'année qu'il couvre : celui de décembre, daté début janvier, reste avec
  décembre.
- **Types** (noms exacts des dossiers) : Banque, Énergie, Eau, Impôts et taxes,
  Assurances, Copropriété, Travaux et entretien, Honoraires, Locataires, Divers.
- **Comment le type est choisi** :
  - relevé du syndic → Copropriété ; quittances, avis d'échéance,
    régularisations, révisions → Locataires ; relevé bancaire → Banque ;
  - facture → le dossier **retenu pour ce fournisseur** (mémoire des
    fournisseurs, page Factures), sinon d'après le type de charge (taxe foncière
    → Impôts et taxes, assurance PNO → Assurances…), une facture d'eau au m³,
    puis le nom du fournisseur et le libellé (EDF → Énergie, Veolia → Eau, frais
    d'une banque → Banque…) ;
  - rien de reconnu → Divers.
  Claude peut aussi forcer le dossier (paramètre `type_archive`), et vous pouvez
  lui dire « range toujours les factures de X dans Travaux » : c'est retenu.
- **Justificatifs envoyés par les formulaires** de l'application (dépense,
  charge non récupérable, relevé du syndic) : copiés aussi dans le dossier du
  bien, nommés « date libellé - montant » (type d'après la clé de répartition,
  le type de charge ou le libellé). Pas de copie si un fichier identique est déjà
  dans le dossier du bien. Pour ceux enregistrés avant : commande
  `archiver_justificatifs` (GUIDE_INSTALLATION_NAS.md, section 9).
- **Sauvegarde allégée** : les justificatifs présents à l'identique dans le
  dossier d'un bien ne sont plus recopiés dans la sauvegarde de chaque nuit
  (`core/sauvegardes.py`, lecture seule des archives).

### Ranger les anciens fichiers (une seule fois)

Les fichiers enregistrés avant ce rangement sont « à plat » dans le dossier du
bien. La commande `ranger_archives` les range une fois pour toutes :

- elle ne regarde que les fichiers posés **directement** dans le dossier
  d'archives de chaque bien (pas vos sous-dossiers, rien ailleurs) ;
- elle ne **supprime rien** et n'**écrase rien** ; les liens de l'application
  (pièces reçues, quittances envoyées) sont mis à jour pour suivre les fichiers ;
- l'année et le type viennent de la fiche de l'application quand le fichier y
  est relié, sinon du nom du fichier ; à défaut, l'année de modification du
  fichier et le dossier Divers, avec la mention **À VÉRIFIER** ;
- **doublons** : deux fichiers au contenu identique sont rangés côte à côte,
  la copie avec « (doublon) » dans son nom ; un « nom-2.pdf » à côté d'un
  « nom.pdf » différent reçoit « (doublon probable) ». À trier ensuite à la main.

**1. Aperçu, sans rien toucher.** Le plus simple : demander à Claude « montre-moi
l'aperçu du rangement des archives » (outil `apercu_rangement_archives`). Ou,
sur le NAS, une tâche du Planificateur de tâches (utilisateur root, exécutée
une fois à la main) :

```bash
docker exec gestion_locative python manage.py ranger_archives > /volume1/docker/gestion-locative/apercu-rangement.txt 2>&1
```

puis ouvrir `apercu-rangement.txt` dans File Station : chaque ligne donne
l'ancien nom → le nouveau chemin, et pourquoi.

**2. Rangement**, une fois l'aperçu vérifié, avec `--apply` :

```bash
docker exec gestion_locative python manage.py ranger_archives --apply > /volume1/docker/gestion-locative/rangement.txt 2>&1
```

Le résultat liste chaque fichier déplacé ; un journal est aussi gardé dans le
dossier des données de l'application (`rangement_archives_AAAAMMJJ-HHMMSS.txt`).
Relancer la commande ensuite ne fait plus rien (« Rien à ranger »). Option
`--immeuble <n°>` pour un seul bien.

### Installation : partager le dossier avec l'application (une fois)

Le conteneur ne voit que ce qu'on lui donne. On lui ajoute une ligne dans le
fichier compose du projet, dans `/volume1/docker/gestion-locative/` (selon
l'installation, il s'appelle `docker-compose.yml` ou
`docker-compose.synology.yml` : prendre celui qui existe), sous `volumes:` du
service `gestion-locative`, juste après la ligne des `logs` :

```yaml
      # Archives des biens (lecture partout, écriture limitée par l'application)
      - "/volume1/CHEMIN/DE/VOS/ARCHIVES:/archives"
```

Sans SSH :

1. **File Station** → `docker/gestion-locative` → clic droit sur le fichier
   compose → **Ouvrir avec Éditeur de texte**, ajoutez la ligne (guillemets
   compris : le chemin peut contenir des espaces), **Enregistrer**.
2. **Panneau de configuration → Planificateur de tâches → Créer → Tâche planifiée
   → Script défini par l'utilisateur**. Nom : « Gestion locative – Appliquer les
   réglages ». Utilisateur : `root`. Programmer : **Exécuter à la date suivante**
   (aujourd'hui), **Ne pas répéter**. Script (adapter les deux lignes marquées) :

   ```bash
   export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"
   COMPOSE=docker-compose.synology.yml                 # <- nom du fichier compose
   ARCHIVES="/volume1/CHEMIN/DE/VOS/ARCHIVES"          # <- même chemin que dans le fichier
   SAUVEGARDES=""                                      # <- chemin des sauvegardes (vide si pas encore ajouté)
   CHROME=""                                           # <- /volume1/docker/veille_chrome_nas/donnees (vide si non utilisé)
   J=/volume1/docker/gestion-locative/journal-compose.txt
   cd /volume1/docker/gestion-locative || exit 1
   {
     date
     if [ ! -d "$ARCHIVES" ]; then
       echo "ARRET : dossier des archives introuvable, rien n'a ete change."; exit 1
     fi
     if [ -n "$SAUVEGARDES" ] && [ ! -d "$SAUVEGARDES" ]; then
       echo "ARRET : dossier des sauvegardes introuvable, rien n'a ete change."; exit 1
     fi
     if [ -n "$CHROME" ] && { [ ! -d "$CHROME/chrome/Downloads" ] || [ ! -d "$CHROME/a-deposer" ]; }; then
       echo "ARRET : dossiers du Chrome du NAS introuvables (mettre a jour veille_chrome_nas d'abord), rien n'a ete change."; exit 1
     fi
     if ! docker compose -p gestion-locative -f "$COMPOSE" config -q; then
       echo "ARRET : erreur dans $COMPOSE, rien n'a ete change."; exit 1
     fi
     echo "== Lancement"; docker compose -p gestion-locative -f "$COMPOSE" up -d gestion-locative
     echo "== Conteneur"; docker ps -a --filter name=gestion_locative --format '{{.Names}} : {{.Status}}'
     echo "== Dossiers partages"; docker inspect gestion_locative --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
   } > "$J" 2>&1
   ```

   Pourquoi ce script est prudent :
   - il vérifie le dossier et le fichier **avant** d'agir : en cas de problème,
     l'application continue de tourner telle quelle ;
   - `-p gestion-locative` garde le nom du projet, donc **la même base de
     données** (un autre nom créerait une base vide) ;
   - `gestion-locative` à la fin ne relance que ce service : un Watchtower
     installé dans un autre projet n'est pas touché ;
   - `export PATH` indique où se trouve `docker` (le Planificateur ne le sait pas
     toujours).

3. Sélectionnez la tâche → **Exécuter**. Le conteneur est recréé (quelques
   secondes) avec le dossier partagé. Le compte rendu est dans
   `docker/gestion-locative/journal-compose.txt`.
4. Vérifiez dans **Réglages** : « Le dossier des archives est accessible ».

Gardez cette tâche : la relancer applique toute modification du fichier compose
ou du `.env`. (Un simple redémarrage du conteneur ne suffit pas : les dossiers
partagés sont fixés à sa création.)

### Choisir le dossier d'un bien

Fiche de l'immeuble → **Modifier** → « Dossier d'archives », ou avec Claude
(« montre-moi les dossiers des archives »). Le chemin s'indique à partir du
dossier partagé (« Bien A/Gestion locative ») ; le chemin complet copié depuis le
NAS ou Windows est aussi accepté : l'application retrouve la partie qui se trouve
dans les archives.

## Retirer l'accès à Claude

- **Dans Claude** : page des connecteurs → Gestion locative → **Déconnecter**.
- **Dans l'application** : **Réglages → Connexions de Claude → Retirer l'accès**.

Sans aucune utilisation pendant 90 jours, la connexion expire d'elle-même.

## En cas de problème

| Symptôme | Que faire |
|---|---|
| « Couldn't reach the MCP server » | L'adresse doit être en `https://` et finir par `/mcp`. Ouverte dans un navigateur en 4G, elle doit afficher une erreur 401 (« Connexion à l'application nécessaire ») : c'est **normal**, le serveur répond. |
| « Bad Request (400) » sur la page de connexion | Le domaine manque dans `DJANGO_ALLOWED_HOSTS` (fichier `.env` du NAS). |
| « Cette application n'est pas enregistrée » | Retirer le connecteur dans Claude et l'ajouter à nouveau. |
| Claude ne voit pas les nouveaux outils après une mise à jour | Dans Claude, déconnecter puis reconnecter le connecteur. |
| « Le dossier des archives n'est pas accessible » | La ligne `volumes` manque ou le chemin est faux (voir l'installation ci-dessus). |

Les messages d'erreur détaillés sont dans le journal du conteneur
`gestion_locative` (Container Manager → Conteneur → Journal).

## Pour les curieux : comment ça marche

- `/mcp` reçoit des messages JSON-RPC (transport « Streamable HTTP » de MCP,
  réponses JSON simples, sans session). Code : `core/mcp.py` (le serveur),
  `core/mcp_outils.py` (les outils), `core/documents.py` (les PDF).
- La connexion suit la spécification d'autorisation MCP (OAuth 2.1) : découverte
  (`/.well-known/...`), enregistrement automatique de Claude, code avec PKCE,
  jetons renouvelés. Seule l'empreinte des jetons est enregistrée en base
  (`core/oauth.py`, repris de l'appli Menus famille).
- Seules les adresses de retour de Claude sont acceptées.

### Avec Claude Code (facultatif)

```bash
claude mcp add --transport http gestion-locative https://gestion.exemple.synology.me/mcp
```
