"""
Justificatifs envoyés par les formulaires de l'application (dépense à répartir,
charge non récupérable, relevé du syndic) : une copie est rangée dans le
dossier d'archives du bien, dans <AAAA>/<Type>/, comme les factures classées
par Claude (core/mcp_outils.py). La sauvegarde allégée (core/sauvegardes.py)
n'a alors plus besoin de les recopier chaque nuit.

- archiver(objet) : juste après l'envoi d'un nouveau justificatif.
- plan() / appliquer() : les justificatifs déjà enregistrés qui n'ont pas
  encore de copie dans les archives (commande archiver_justificatifs, aperçu
  par défaut, --apply pour copier).

L'écriture passe par core/archives.py : nouveaux fichiers seulement, jamais
d'écrasement. Un fichier déjà présent à l'identique dans le dossier du bien
(par exemple une facture déjà classée par Claude) n'est pas recopié.
"""
import logging
from pathlib import Path

from . import archives, rangement

journal = logging.getLogger(__name__)


def _description(objet):
    """Année, date, libellé, montant et type d'archive d'une fiche avec justificatif."""
    from .models import ChargeFiscale, ReleveCopropriete

    if isinstance(objet, ReleveCopropriete):
        libelle = objet.libelle or objet.get_nature_display().split(' (')[0]
        return {'annee': objet.date.year, 'date': objet.date, 'libelle': f"Syndic - {libelle}",
                'montant': objet.montant, 'type_archive': 'copropriete'}
    if isinstance(objet, ChargeFiscale):
        return {'annee': objet.date_facture.year if objet.date_facture else objet.annee,
                'date': objet.date_facture, 'libelle': objet.libelle or objet.get_type_charge_display(),
                'montant': objet.montant,
                'type_archive': rangement.type_pour_facture(type_charge=objet.type_charge, libelle=objet.libelle)}
    # Dépense à répartir : le libellé, puis le nom de la clé (« Électricité communs »...).
    cle = objet.cle_repartition.nom if objet.cle_repartition_id else ''
    type_archive = 'impots' if objet.est_une_taxe else rangement.type_pour_facture(
        volume_m3=objet.volume_m3, fournisseur=objet.libelle, libelle=cle)
    return {'annee': objet.date.year, 'date': objet.date, 'libelle': objet.libelle,
            'montant': objet.montant, 'type_archive': type_archive}


def nom_archive(description, extension, montant=None):
    """« 2026-11-28 Libellé - 123,45 €.pdf » (année seule si la date n'est pas connue)."""
    montant = description['montant'] if montant is None else montant
    debut = f"{description['date']:%Y-%m-%d}" if description['date'] else str(description['annee'])
    montant_texte = f"{montant:.2f}".replace('.', ',')
    return f"{debut} {description['libelle'].strip()} - {montant_texte} €{extension.lower()}"


def _contenu(objet):
    with objet.justificatif.storage.open(objet.justificatif.name, 'rb') as fichier:
        return fichier.read()


def _destination(objet, montant=None):
    description = _description(objet)
    nom = archives.nom_de_fichier_sur(nom_archive(description, Path(objet.justificatif.name).suffix, montant))
    return description, nom


def archiver(objet, montant=None):
    """Copie le justificatif de la fiche dans le dossier d'archives de son bien.

    montant : montant à écrire dans le nom (le total de la facture, quand la
    fiche n'en porte qu'une partie).

    Returns:
        Chemin relatif de la copie (déjà présente ou nouvelle), ou None si la
        fiche n'a pas de justificatif ou le bien pas de dossier d'archives.
    Raises:
        archives.ErreurArchives, OSError
    """
    if not objet.justificatif or not objet.immeuble.dossier_archives:
        return None
    contenu = _contenu(objet)
    deja = archives.copie_dans_le_bien(objet.immeuble, contenu)
    if deja:
        return deja
    description, nom = _destination(objet, montant)
    return archives.enregistrer_nouveau_fichier(objet.immeuble, nom, contenu, annee=description['annee'],
                                                type_archive=description['type_archive'])


def archiver_sans_bloquer(objet, montant=None):
    """Comme archiver(), mais un échec n'empêche pas l'enregistrement de la fiche.

    Returns:
        Message d'avertissement à montrer à la personne, ou None si tout va bien.
    """
    try:
        archiver(objet, montant)
    except (archives.ErreurArchives, OSError) as erreur:
        journal.warning("Justificatif %s non copié dans les archives : %s", objet.justificatif.name, erreur)
        return f"Justificatif enregistré, mais pas copié dans les archives du bien : {erreur}"
    return None


# --------------------------------------------------------------------------- anciens justificatifs

def fiches_avec_justificatif():
    """Une fiche par fichier justificatif : le relevé de copropriété avant ses
    fiches, la dépense avant la charge qui partage son fichier."""
    from .models import ChargeFiscale, Depense, ReleveCopropriete

    vus = set()
    for modele in (ReleveCopropriete, Depense, ChargeFiscale):
        fiches = (modele.objects.exclude(justificatif='').exclude(justificatif__isnull=True)
                  .select_related('immeuble').order_by('pk'))
        for fiche in fiches:
            if fiche.justificatif.name not in vus:
                vus.add(fiche.justificatif.name)
                yield fiche


def plan():
    """Ce que ferait appliquer() : une ligne par justificatif, sans rien écrire.

    Returns:
        liste de dicts : fiche, justificatif (chemin dans media), etat
        ('a_copier', 'deja', 'sans_dossier', 'absent', 'erreur'), detail.
    """
    lignes = []
    for fiche in fiches_avec_justificatif():
        ligne = {'fiche': fiche, 'justificatif': fiche.justificatif.name, 'etat': '', 'detail': ''}
        lignes.append(ligne)
        if not fiche.immeuble.dossier_archives:
            ligne.update(etat='sans_dossier', detail=f"« {fiche.immeuble.nom} » n'a pas de dossier d'archives")
            continue
        try:
            contenu = _contenu(fiche)
        except OSError:
            ligne.update(etat='absent', detail="fichier introuvable dans l'application")
            continue
        try:
            deja = archives.copie_dans_le_bien(fiche.immeuble, contenu)
            if deja:
                ligne.update(etat='deja', detail=deja)
                continue
            description, nom = _destination(fiche)
            archives.dossier_du_bien(fiche.immeuble)  # dossier accessible et autorisé ?
            ligne.update(etat='a_copier', detail=(
                f"{archives.normaliser(fiche.immeuble.dossier_archives)}/{description['annee']}/"
                f"{archives.TYPES_ARCHIVE[description['type_archive']]}/{nom}"))
        except (archives.ErreurArchives, OSError) as erreur:
            ligne.update(etat='erreur', detail=str(erreur))
    return lignes


def appliquer(lignes):
    """Copie les justificatifs « à copier » du plan. Renvoie (copiés, erreurs)."""
    copies, erreurs = [], []
    for ligne in lignes:
        if ligne['etat'] != 'a_copier':
            continue
        try:
            copies.append((ligne['justificatif'], archiver(ligne['fiche'])))
        except (archives.ErreurArchives, OSError) as erreur:
            erreurs.append((ligne['justificatif'], str(erreur)))
    return copies, erreurs
