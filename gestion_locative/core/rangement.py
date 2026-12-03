"""
Rangement des archives du NAS : dans quel dossier <AAAA>/<Type> va un document.

Deux usages :
- à l'écriture (outils du connecteur, envoi des quittances) : type_pour_facture()
  et type_pour_document() déduisent le type quand Claude ne l'a pas donné ;
- une seule fois, pour les fichiers déjà posés « à plat » dans le dossier d'un
  bien : planifier() prépare le rangement sans rien toucher (aperçu), puis
  appliquer() déplace les fichiers et met à jour les chemins enregistrés en
  base (commande « ranger_archives --apply »).

Règles du rangement des anciens fichiers :
- seulement les fichiers posés directement dans le dossier d'archives d'un
  bien (jamais ses sous-dossiers, jamais ailleurs) ;
- rien n'est supprimé ni écrasé : chaque fichier est déplacé vers un nom libre ;
- deux fichiers identiques : le second est rangé aussi, avec « (doublon) » dans
  son nom ; un « nom-2.pdf » à côté d'un « nom.pdf » différent reçoit
  « (doublon probable) » : à regarder et trier à la main.

Les fichiers téléversés dans l'application (justificatifs) restent, eux, dans
son propre dossier « media » : ce rangement ne les concerne pas.
"""
import datetime
import hashlib
import os
import re
import unicodedata
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import archives
from .archives import TYPES_ARCHIVE

# --------------------------------------------------------------------------- déduction du type

# Mots-clés cherchés dans le nom du fournisseur, puis dans le libellé ou le nom
# du fichier : la première famille qui correspond l'emporte (ordre important :
# « fonds de travaux » est de la copropriété, « assurance emprunt » une assurance).
# Mots entiers seulement, sans accents ni majuscules : « eau » ne se trouve pas
# dans « bureau » ni dans « réseau ».
MOTS_CLES = [
    ('copropriete', ['syndic', 'copropriete', 'copro', 'appel de fonds', 'appels de fonds',
                     'assemblee generale', 'fonds de travaux']),
    ('impots', ['taxe fonciere', 'taxes foncieres', 'impot', 'impots', 'teom', 'ordures menageres', 'dgfip',
                'finances publiques', 'tresor public', 'avis d imposition', 'cfe', 'taxe d habitation']),
    ('assurances', ['assurance', 'assurances', 'assureur', 'pno', 'axa', 'maif', 'macif', 'allianz',
                    'groupama', 'matmut', 'generali', 'gmf', 'mma']),
    ('banque', ['banque', 'bancaire', 'bancaires', 'releve de compte', 'releve de comptes', 'extrait de compte',
                'agios', 'credit agricole', 'banque populaire', 'caisse d epargne', 'bnp', 'societe generale',
                'lcl', 'credit mutuel', 'cic', 'banque postale', 'boursorama', 'fortuneo', 'pret', 'emprunt',
                'tableau d amortissement']),
    ('honoraires', ['honoraires', 'honoraire', 'comptable', 'comptabilite', 'expert comptable', 'notaire',
                    'avocat', 'huissier', 'commissaire de justice', 'frais de gestion', 'cotisation']),
    ('travaux', ['travaux', 'artisan', 'plombier', 'plomberie', 'electricien', 'peintre', 'peinture',
                 'menuisier', 'menuiserie', 'serrurier', 'serrurerie', 'chauffagiste', 'couvreur', 'toiture',
                 'maconnerie', 'vitrier', 'carrelage', 'entretien', 'reparation', 'reparations', 'depannage',
                 'fournitures', 'quincaillerie', 'leroy merlin', 'castorama', 'bricomarche', 'brico depot',
                 'point p', 'ramonage', 'chaudiere', 'ascenseur', 'nettoyage', 'menage', 'jardinage', 'elagage',
                 'deratisation', 'desinsectisation', 'diagnostic', 'diagnostics', 'dpe']),
    ('locataires', ['quittance', 'quittances', 'avis echeance', 'avis d echeance', 'regularisation charges',
                    'regularisation des charges', 'revision loyer', 'revision du loyer', 'solde tout compte',
                    'solde de tout compte', 'etat des lieux', 'bail', 'locataire', 'locataires', 'loyer',
                    'loyers', 'depot de garantie']),
    ('eau', ['eau', 'eaux', 'assainissement', 'veolia', 'suez', 'saur', 'regie des eaux']),
    ('energie', ['edf', 'engie', 'gdf', 'electricite', 'elec', 'gaz', 'energie', 'energies', 'totalenergies',
                 'enedis', 'grdf', 'fioul', 'ekwateur', 'chauffage']),
]

# Type de charge déductible -> dossier.
PAR_TYPE_DE_CHARGE = {
    'INTERETS': 'banque',
    'ASSURANCE_EMPRUNT': 'assurances',
    'ASSURANCE_PNO': 'assurances',
    'TRAVAUX': 'travaux',
    'TAXE_FONCIERE': 'impots',
    'FRAIS_COMPTABLE': 'honoraires',
    'FRAIS_COPROPRIETE': 'copropriete',
    'FONDS_TRAVAUX': 'copropriete',
}
# « Frais de gestion » couvre aussi bien les honoraires d'une agence que les
# frais bancaires : on regarde d'abord le nom du fournisseur (Banque Populaire
# -> Banque), et ce type ne sert qu'en dernier recours.
PAR_TYPE_DE_CHARGE_SI_RIEN_D_AUTRE = {
    'FRAIS_GESTION': 'honoraires',
}


def texte_simple(texte):
    """« L'Électricité d'été » -> « l electricite d ete » (entouré d'espaces)."""
    texte = unicodedata.normalize('NFKD', texte or '')
    texte = ''.join(c for c in texte if not unicodedata.combining(c)).lower()
    return ' ' + ' '.join(re.findall(r'[a-z0-9]+', texte)) + ' '


_MOTS_CLES_SIMPLES = [(code, [texte_simple(mot) for mot in mots]) for code, mots in MOTS_CLES]


def type_par_mots_cles(*textes):
    """Premier type reconnu dans les textes, pris dans l'ordre donné (ou None)."""
    for texte in textes:
        simple = texte_simple(texte)
        for code, mots in _MOTS_CLES_SIMPLES:
            if any(mot in simple for mot in mots):
                return code
    return None


def verifier_type(type_archive):
    """Code de type donné par Claude ou la personne : vérifié, ou None s'il est vide."""
    if type_archive in (None, ''):
        return None
    if type_archive not in TYPES_ARCHIVE:
        raise archives.ErreurArchives(f"type_archive : valeurs possibles {', '.join(TYPES_ARCHIVE)}.")
    return type_archive


def type_pour_facture(type_archive=None, memoire=None, volume_m3=None, type_charge='', fournisseur='',
                      libelle=''):
    """Dossier d'une facture : choix explicite, sinon mémoire du fournisseur,
    sinon facture d'eau (m³), type de charge déductible, mots-clés, et enfin Divers."""
    choisi = verifier_type(type_archive)
    if choisi:
        return choisi
    if memoire is not None:
        if memoire.type_archive:
            return memoire.type_archive
        if memoire.destination == 'COPROPRIETE':
            return 'copropriete'
    if volume_m3:
        return 'eau'
    if type_charge in PAR_TYPE_DE_CHARGE:
        return PAR_TYPE_DE_CHARGE[type_charge]
    return (type_par_mots_cles(fournisseur, libelle) or PAR_TYPE_DE_CHARGE_SI_RIEN_D_AUTRE.get(type_charge)
            or 'divers')


def type_pour_document(type_archive=None, nom_fichier='', nom_origine='', resume='', est_csv=False):
    """Dossier d'un document classé sans être une facture (relevé, courrier...).

    Un relevé bancaire (fichier CSV, ou « relevé » sans autre indice) va dans Banque.
    """
    choisi = verifier_type(type_archive)
    if choisi:
        return choisi
    if est_csv:
        return 'banque'
    trouve = type_par_mots_cles(nom_fichier, nom_origine)
    if trouve:
        return trouve
    if any(' releve ' in texte_simple(t) or ' releves ' in texte_simple(t) for t in (nom_fichier, nom_origine, resume)):
        return 'banque'
    return type_par_mots_cles(resume) or 'divers'


# --------------------------------------------------------------------------- rangement des anciens fichiers

_DATE_EN_TETE = re.compile(r'^(\d{4})[-_. ]?(\d{2})(?:[-_. ]?(\d{2}))?(?!\d)')
_DATES = re.compile(r'(?<!\d)(\d{4})-(\d{2})(?:-(\d{2}))?(?!\d)')
_ANNEE = re.compile(r'(?<!\d)((?:19|20)\d{2})(?!\d)')
_FACTURE = re.compile(r'^\d{4}-\d{2}-\d{2} (.+?) - ')
_SUFFIXE_COPIE = [re.compile(r'^(.*)-(\d{1,3})$'), re.compile(r'^(.*) \((\d{1,3})\)$')]


def _annee_plausible(annee):
    return 1990 <= annee <= timezone.localdate().year + 1


def est_un_releve(*textes):
    """Le document est-il un relevé (de compte) ? « Relevé » dans un de ses noms."""
    return any(mot in texte_simple(t) for t in textes for mot in (' releve ', ' releves '))


def annee_d_un_releve(date_du_releve):
    """Année couverte par un relevé : celui daté du 5 janvier (relevé de décembre)
    va avec l'année précédente. Un relevé couvre les jours qui précèdent sa date :
    on recule de 15 jours."""
    return (date_du_releve - datetime.timedelta(days=15)).year


def date_en_tete(nom):
    """Date complète au début d'un nom (« 2026-01-05 ... »), ou None."""
    trouve = _DATE_EN_TETE.match(nom)
    if trouve and trouve.group(3):
        try:
            return datetime.date(int(trouve.group(1)), int(trouve.group(2)), int(trouve.group(3)))
        except ValueError:
            return None
    return None


def annee_en_tete(nom):
    """Année d'un nom qui commence par une date (« 2026-11-27 ... », « 2026-11 ... »)."""
    trouve = _DATE_EN_TETE.match(nom)
    if trouve and 1 <= int(trouve.group(2)) <= 12 and _annee_plausible(int(trouve.group(1))):
        return int(trouve.group(1))
    return None


def _annee_dans_le_nom(nom):
    for trouve in _ANNEE.finditer(nom):
        if _annee_plausible(int(trouve.group(1))):
            return int(trouve.group(1))
    return None


def _annee_de_modification(chemin):
    moment = datetime.datetime.fromtimestamp(chemin.stat().st_mtime, tz=datetime.timezone.utc)
    return timezone.localtime(moment).year


def _empreinte(chemin):
    calcul = hashlib.sha256()
    with open(chemin, 'rb') as fichier:
        for morceau in iter(lambda: fichier.read(1024 * 1024), b''):
            calcul.update(morceau)
    return calcul.hexdigest()


def _document_de_l_application(nom):
    """Document fabriqué par l'application (quittance, régularisation...) : son année."""
    from .documents import PREFIXES

    for type_document, prefixe in PREFIXES.items():
        if nom.startswith(prefixe + ' '):
            dates = [int(d[0]) for d in _DATES.findall(nom[len(prefixe):]) if _annee_plausible(int(d[0]))]
            if not dates:
                return None
            # Régularisation : l'année de la fin de la période ; sinon la première date.
            return dates[-1] if type_document == 'regularisation' else dates[0]
    return None


class _Base:
    """Ce que la base sait des fichiers archivés (pièces reçues, quittances envoyées)."""

    def __init__(self):
        from .models import EnvoiEmail, Fournisseur, PieceRecue, ReleveCopropriete

        self.pieces = {}
        for piece in PieceRecue.objects.exclude(chemin_archive='').select_related(
                'fournisseur', 'depense', 'charge_fiscale'):
            self.pieces.setdefault(piece.chemin_archive, []).append(piece)
        self.envois = {}
        for envoi in EnvoiEmail.objects.exclude(chemin_archive=''):
            self.envois.setdefault(envoi.chemin_archive, []).append(envoi)
        self.justificatifs_copro = set(
            ReleveCopropriete.objects.exclude(justificatif='').values_list('justificatif', flat=True))
        self.fournisseurs = list(Fournisseur.objects.all())

    def fournisseur(self, nom, immeubles):
        cle = nom.strip().casefold()
        trouves = [f for f in self.fournisseurs if f.nom.strip().casefold() == cle]
        du_bien = [f for f in trouves if f.immeuble_id in immeubles]
        return (du_bien or trouves or [None])[0]


def _classer(chemin, relatif, base, immeubles):
    """(année, type, d'où vient la déduction, à vérifier ?, liens en base) d'un fichier."""
    nom = chemin.name
    liens = []
    pieces = base.pieces.get(relatif, [])
    envois = base.envois.get(relatif, [])
    liens += [f"pièce reçue n° {p.pk}" for p in pieces]
    liens += [f"envoi n° {e.pk}" for e in envois]

    if pieces:
        piece = pieces[0]
        if piece.fournisseur_id or piece.depense_id or piece.charge_fiscale_id:
            if piece.fichier.name in base.justificatifs_copro:
                type_archive = 'copropriete'
            else:
                depense, charge = piece.depense, piece.charge_fiscale
                type_archive = type_pour_facture(
                    memoire=piece.fournisseur, volume_m3=depense.volume_m3 if depense else None,
                    type_charge=charge.type_charge if charge else '',
                    fournisseur=piece.fournisseur.nom if piece.fournisseur else '',
                    libelle=(depense.libelle if depense else charge.libelle if charge else '') + ' ' + nom)
        elif piece.fichier.name in base.justificatifs_copro:
            type_archive = 'copropriete'
        else:
            type_archive = type_pour_document(nom_fichier=nom, nom_origine=piece.nom_origine,
                                              resume=piece.resultat, est_csv=piece.est_texte)
        date_document = piece.date_document or date_en_tete(nom)
        if type_archive == 'banque' and date_document and (piece.est_texte or est_un_releve(nom, piece.nom_origine)):
            annee = annee_d_un_releve(date_document)
        else:
            annee = (date_document.year if date_document else None) or annee_en_tete(nom) \
                or timezone.localtime(piece.recue_le).year
        return annee, type_archive, "fiche de l'application", type_archive == 'divers', liens

    if envois:
        envoi = envois[0]
        annee = envoi.periode.year if envoi.periode else (
            _document_de_l_application(nom) or _annee_de_modification(chemin))
        return annee, 'locataires', "fiche de l'application", False, liens

    annee = _document_de_l_application(nom)
    if annee:
        return annee, 'locataires', "nom du fichier : document de l'application", False, liens

    facture = _FACTURE.match(nom)
    if facture:
        memoire = base.fournisseur(facture.group(1), immeubles)
        type_archive = type_pour_facture(memoire=memoire, fournisseur=facture.group(1), libelle=nom)
        origine = f"mémoire du fournisseur « {memoire.nom} »" if memoire and (
            memoire.type_archive or memoire.destination == 'COPROPRIETE') else "nom du fichier"
        annee = annee_en_tete(nom)
        if annee:
            return annee, type_archive, origine, type_archive == 'divers', liens
        return _annee_de_modification(chemin), type_archive, "date de modification du fichier", True, liens

    type_archive = type_par_mots_cles(nom) or 'divers'
    annee = annee_en_tete(nom) or _annee_dans_le_nom(nom)
    if annee:
        return annee, type_archive, "nom du fichier", type_archive == 'divers', liens
    return (_annee_de_modification(chemin), type_archive, "date de modification du fichier", True, liens)


def _avec_mention(nom, mention):
    racine_nom, extension = os.path.splitext(nom)
    return f"{racine_nom} ({mention}){extension}"


def _nom_libre(nom, pris):
    """Nom pas encore pris (comparaison sans casse) : « nom », sinon « nom-2 », « nom-3 »..."""
    racine_nom, extension = os.path.splitext(nom)
    for numero in range(1, 1000):
        candidat = nom if numero == 1 else f"{racine_nom}-{numero}{extension}"
        if candidat.casefold() not in pris:
            return candidat
    raise archives.ErreurArchives(f"Aucun nom libre pour « {nom} ».")


def _contenu_du_dossier_de_rangement(dossier, annee, type_archive):
    """{nom (sans casse): empreinte paresseuse} des fichiers déjà rangés à cet endroit."""
    annee_dossier = archives._trouver_sous_dossier(dossier, str(annee))
    if annee_dossier is None:
        return {}
    type_dossier = archives._trouver_sous_dossier(annee_dossier, TYPES_ARCHIVE[type_archive])
    if type_dossier is None:
        return {}
    return {e.name.casefold(): e for e in type_dossier.iterdir() if not e.is_symlink() and e.is_file()}


def _planifier_dossier(dossier, immeubles, base):
    fichiers, sous_dossiers = archives.fichiers_a_plat(dossier)
    ids = {i.pk for i in immeubles}
    elements = []
    for chemin in fichiers:
        relatif = archives.relatif_depuis(chemin)
        annee, type_archive, origine, a_verifier, liens = _classer(chemin, relatif, base, ids)
        elements.append({
            'chemin': chemin, 'ancien': relatif, 'nom': chemin.name, 'annee': annee,
            'type_archive': type_archive, 'origine': origine, 'a_verifier': a_verifier, 'liens': liens,
            'empreinte': _empreinte(chemin), 'doublon': '', 'doublon_de': '',
        })

    # Doublons identiques : même contenu. On garde le nom de l'original
    # (relié à l'application de préférence, puis sans suffixe, puis le plus court).
    par_empreinte = {}
    for element in elements:
        par_empreinte.setdefault(element['empreinte'], []).append(element)
    for groupe in par_empreinte.values():
        if len(groupe) < 2:
            continue
        groupe.sort(key=lambda e: (not e['liens'], any(m.match(os.path.splitext(e['nom'])[0])
                                                       for m in _SUFFIXE_COPIE), len(e['nom']), e['nom']))
        original = groupe[0]
        for copie in groupe[1:]:
            # Rangée à côté de son original, pour qu'on les voie ensemble.
            copie.update(doublon='identique', doublon_de=original['nom'], annee=original['annee'],
                         type_archive=original['type_archive'], a_verifier=original['a_verifier'],
                         origine="comme son original")

    # Doublons probables : « nom-2.pdf » ou « nom (2).pdf » à côté d'un « nom.pdf » différent.
    par_nom = {e['nom']: e for e in elements}
    for element in elements:
        if element['doublon']:
            continue
        racine_nom, extension = os.path.splitext(element['nom'])
        for motif in _SUFFIXE_COPIE:
            trouve = motif.match(racine_nom)
            if trouve and (trouve.group(1) + extension) in par_nom:
                element['doublon'] = 'probable'
                element['doublon_de'] = trouve.group(1) + extension
                break

    # Noms d'arrivée : jamais deux fois le même, ni celui d'un fichier déjà rangé.
    pris = {}
    deplacements = []
    for element in sorted(elements, key=lambda e: (bool(e['doublon']), e['nom'].lower())):
        cle = (element['annee'], element['type_archive'])
        if cle not in pris:
            pris[cle] = _contenu_du_dossier_de_rangement(dossier, *cle)
        nom = element['nom']
        if element['doublon'] == 'identique':
            nom = _avec_mention(nom, 'doublon')
        elif element['doublon'] == 'probable':
            nom = _avec_mention(nom, 'doublon probable')
        deja = pris[cle].get(nom.casefold())
        if deja is not None and not element['doublon'] and isinstance(deja, Path) \
                and _empreinte(deja) == element['empreinte']:
            element['doublon'] = 'identique'
            element['doublon_de'] = f"{element['annee']}/{TYPES_ARCHIVE[element['type_archive']]}/{deja.name}"
            nom = _avec_mention(nom, 'doublon')
        voulu = nom
        nom = _nom_libre(nom, pris[cle])
        pris[cle][nom.casefold()] = True
        dossier_relatif = f"{element['annee']}/{TYPES_ARCHIVE[element['type_archive']]}"
        deplacements.append({
            'source': element['chemin'],
            'ancien': element['nom'],
            'nouveau': f"{dossier_relatif}/{nom}",
            'nom': nom,
            'annee': element['annee'],
            'type_archive': element['type_archive'],
            'type': TYPES_ARCHIVE[element['type_archive']],
            'origine': element['origine'],
            'a_verifier': element['a_verifier'],
            'doublon': element['doublon'],
            'doublon_de': element['doublon_de'],
            'nom_deja_pris': nom != voulu,
            'lie_a': element['liens'],
        })
    deplacements.sort(key=lambda d: (d['annee'], d['type'], d['nom'].lower()))
    return {
        'dossier': archives.relatif_depuis(dossier),
        'chemin_absolu': dossier,
        'immeubles': [i.nom for i in immeubles],
        'deplacements': deplacements,
        # Les dossiers d'année sont ceux du rangement ; les autres sont laissés tels quels.
        'sous_dossiers_non_touches': [n for n in sous_dossiers if not re.fullmatch(r'\d{4}', n)],
    }


def planifier(immeubles=None):
    """Plan du rangement des fichiers posés à plat (rien n'est touché).

    Un dossier partagé par plusieurs immeubles n'est traité qu'une fois.
    """
    from .models import Immeuble

    if immeubles is None:
        immeubles = Immeuble.objects.exclude(dossier_archives='').order_by('nom')
    base = _Base()
    dossiers, erreurs = {}, []
    for immeuble in immeubles:
        try:
            dossier = archives.dossier_du_bien(immeuble)
        except archives.ErreurArchives as erreur:
            erreurs.append(f"{immeuble.nom} : {erreur}")
            continue
        dossiers.setdefault(dossier, []).append(immeuble)
    plan = []
    for dossier, liste in dossiers.items():
        try:
            plan.append(_planifier_dossier(dossier, liste, base))
        except (OSError, archives.ErreurArchives) as erreur:
            erreurs.append(f"Dossier « {archives.relatif_depuis(dossier)} » non traité : {erreur}")
    tous = [d for p in plan for d in p['deplacements']]
    return {
        'dossiers': plan,
        'erreurs': erreurs,
        'totaux': {
            'fichiers': len(tous),
            'a_verifier': sum(d['a_verifier'] for d in tous),
            'doublons': sum(d['doublon'] == 'identique' for d in tous),
            'doublons_probables': sum(d['doublon'] == 'probable' for d in tous),
            'relies_a_l_application': sum(bool(d['lie_a']) for d in tous),
        },
    }


def _mettre_a_jour_la_base(ancien, nouveau):
    """Les fiches qui pointaient vers l'ancien chemin pointent vers le nouveau."""
    from .models import EnvoiEmail, PieceRecue

    nombre = 0
    for piece in PieceRecue.objects.filter(chemin_archive=ancien):
        piece.chemin_archive = nouveau
        piece.resultat = piece.resultat.replace(f"« {ancien} »", f"« {nouveau} »")
        piece.save(update_fields=['chemin_archive', 'resultat'])
        nombre += 1
    nombre += EnvoiEmail.objects.filter(chemin_archive=ancien).update(chemin_archive=nouveau)
    return nombre


class _Journal:
    """Journal des déplacements, écrit ligne par ligne (une coupure en cours de route
    laisse la trace de ce qui a déjà été fait) dans le dossier des données."""

    def __init__(self, ecrire):
        self.ecrire = ecrire
        self.chemin = Path(settings.DOSSIER_DONNEES) / \
            f"rangement_archives_{timezone.localtime():%Y%m%d-%H%M%S}.txt"
        try:
            self.fichier = open(self.chemin, 'x', encoding='utf-8')
        except OSError as erreur:
            ecrire(f"⚠️ Journal impossible à créer ({erreur}) : les déplacements sont affichés ici seulement.")
            self.fichier = self.chemin = None

    def ligne(self, texte, afficher=False):
        if self.fichier:
            self.fichier.write(texte + '\n')
            self.fichier.flush()
        if afficher or not self.fichier:
            self.ecrire(texte)

    def fermer(self):
        if self.fichier:
            self.fichier.close()


def appliquer(plan, ecrire=print):
    """Déplace les fichiers prévus par planifier() et met à jour la base.

    Chaque fichier est vérifié juste avant d'être déplacé (toujours là, à sa
    place) ; une erreur sur un fichier n'arrête pas les autres. Si la base ne
    peut pas être mise à jour, le fichier est remis à sa place.
    Renvoie {'deplaces': n, 'erreurs': [...], 'journal': chemin du journal}.
    """
    resultat = {'deplaces': 0, 'erreurs': [], 'journal': None}
    journal = _Journal(ecrire)
    journal.ligne(f"Rangement des archives du {timezone.localtime():%d/%m/%Y %H:%M}")
    try:
        for dossier in plan['dossiers']:
            racine_bien = dossier['chemin_absolu']
            journal.ligne(f"\nDossier « {dossier['dossier']} » ({', '.join(dossier['immeubles'])})")
            for deplacement in dossier['deplacements']:
                source = deplacement['source']
                ancien = archives.relatif_depuis(source)
                try:
                    if source.is_symlink() or not source.is_file() or source.parent != racine_bien:
                        raise archives.ErreurArchives("fichier introuvable (déplacé ou supprimé entre-temps)")
                    cible_dossier = archives.dossier_de_rangement(
                        racine_bien, deplacement['annee'], deplacement['type_archive'])
                    deja = {e.name.casefold() for e in cible_dossier.iterdir()}
                    cible = cible_dossier / _nom_libre(deplacement['nom'], deja)
                    archives.deplacer_sans_ecraser(source, cible)
                except (OSError, archives.ErreurArchives) as erreur:
                    resultat['erreurs'].append(f"{ancien} : {erreur}")
                    journal.ligne(f"  ÉCHEC (laissé à sa place) {ancien} : {erreur}", afficher=True)
                    continue
                nouveau = archives.relatif_depuis(cible)
                try:
                    with transaction.atomic():
                        fiches = _mettre_a_jour_la_base(ancien, nouveau)
                except Exception as erreur:  # la base refuse : on remet le fichier en place
                    try:
                        archives.deplacer_sans_ecraser(cible, source)
                        retour = "fichier remis à sa place"
                    except OSError as autre:
                        retour = f"fichier resté dans « {nouveau} » ({autre})"
                    resultat['erreurs'].append(f"{ancien} : base non mise à jour ({erreur}), {retour}")
                    journal.ligne(f"  ÉCHEC {ancien} : base non mise à jour ({erreur}), {retour}", afficher=True)
                    continue
                resultat['deplaces'] += 1
                journal.ligne(f"  {ancien}  ->  {nouveau}"
                              + (f"  ({fiches} fiche(s) de l'application mise(s) à jour)" if fiches else ''))
    finally:
        journal.fermer()
    resultat['journal'] = str(journal.chemin) if journal.chemin else None
    return resultat


def texte_du_plan(plan):
    """Plan lisible (pour la commande ranger_archives)."""
    lignes = []
    for dossier in plan['dossiers']:
        lignes.append(f"=== Dossier « {dossier['dossier']} » ({', '.join(dossier['immeubles'])}) ===")
        if not dossier['deplacements']:
            lignes.append("Rien à ranger : aucun fichier posé à plat.")
        for d in dossier['deplacements']:
            notes = [d['origine']]
            if d['lie_a']:
                notes.append("relié à l'application : " + ", ".join(d['lie_a']))
            if d['doublon'] == 'identique':
                notes.append(f"DOUBLON identique à « {d['doublon_de']} »")
            elif d['doublon'] == 'probable':
                notes.append(f"DOUBLON PROBABLE de « {d['doublon_de']} » (contenu différent)")
            if d['nom_deja_pris']:
                notes.append("nom déjà pris à l'arrivée : numéro ajouté")
            if d['a_verifier']:
                notes.append("À VÉRIFIER")
            lignes.append(f"  {d['ancien']}\n      -> {d['nouveau']}\n      ({' ; '.join(notes)})")
        if dossier['sous_dossiers_non_touches']:
            lignes.append("Autres sous-dossiers, laissés tels quels : "
                          + ", ".join(dossier['sous_dossiers_non_touches']))
        lignes.append('')
    for erreur in plan['erreurs']:
        lignes.append(f"⚠️ {erreur}")
    t = plan['totaux']
    lignes.append(f"Total : {t['fichiers']} fichier(s) à ranger, dont {t['a_verifier']} à vérifier, "
                  f"{t['doublons']} doublon(s) identique(s), {t['doublons_probables']} doublon(s) probable(s), "
                  f"{t['relies_a_l_application']} relié(s) à l'application.")
    return '\n'.join(lignes)
