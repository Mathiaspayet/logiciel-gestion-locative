"""
Point trimestriel au comptable (TVA).

Chaque trimestre, la personne envoie au comptable les justificatifs du
trimestre (dépôt sur le portail du cabinet) et un petit e-mail qui les liste,
avec les informations utiles (nouveaux loyers, régularisations, factures payées
par le compte personnel). Ce module rassemble tout cela :

- contenu() : les documents du trimestre (factures classées, relevés, dépenses
  et charges saisies à la main), les loyers soumis à TVA, les nouveaux loyers,
  les régularisations ;
- brouillon() : l'objet et le texte de l'e-mail, sur le modèle habituel ;
- fichier_zip() : tous les justificatifs et les avis d'échéance des baux soumis
  à TVA, en un seul fichier à déposer sur le portail.

Claude s'en sert avec l'outil preparer_point_comptable, puis écrit le brouillon
dans la boîte Gmail de la personne, qui le relit et l'envoie elle-même.
"""
import datetime
import io
import logging
import os
import zipfile
from decimal import Decimal

from django.core import signing
from django.db.models import Q

journal = logging.getLogger(__name__)

SEL_LIEN = 'gestion-locative.point-comptable'
DUREE_LIEN = 7 * 24 * 3600


class ErreurComptable(Exception):
    """Erreur expliquée en français."""


def bornes(annee, trimestre):
    if not 1 <= trimestre <= 4 or not 1990 <= annee <= 2100:
        raise ErreurComptable("Trimestre invalide (1 à 4) ou année invalide.")
    debut = datetime.date(annee, 3 * trimestre - 2, 1)
    fin = (datetime.date(annee + (trimestre == 4), (3 * trimestre) % 12 + 1, 1) - datetime.timedelta(days=1))
    return debut, fin


def cle(annee, trimestre):
    return f"{annee}-T{trimestre}"


def trimestre_precedent(jour):
    trimestre = (jour.month - 1) // 3 + 1
    return (jour.year - 1, 4) if trimestre == 1 else (jour.year, trimestre - 1)


def ordinal(trimestre):
    return "1er" if trimestre == 1 else f"{trimestre}e"


# Biens d'un propriétaire « non suivi par le comptable » (déclarés par lui-même) : hors du point
HORS_COMPTABLE = Q(immeuble__proprietaire__suivi_comptable=False)


def _euros(montant):
    entier, decimales = f"{Decimal(montant):,.2f}".split('.')
    return f"{entier.replace(',', ' ')},{decimales} €"


def _locataires(bail):
    noms = [o.nom for o in bail.occupants.all() if o.role == 'LOCATAIRE']
    return " et ".join(noms) if noms else ""


def _date_piece(piece):
    return piece.date_document or piece.traitee_le.date()


def _pieces(debut, fin):
    """Pièces traitées dont le document date du trimestre (à défaut : traitées pendant)."""
    from .models import PieceRecue

    candidates = PieceRecue.objects.filter(statut='TRAITEE').filter(
        Q(date_document__range=(debut, fin)) | Q(date_document__isnull=True, traitee_le__date__range=(debut, fin))
    ).exclude(HORS_COMPTABLE).select_related('immeuble', 'fournisseur', 'depense', 'charge_fiscale')
    return sorted(candidates, key=_date_piece)


def _charges_du_trimestre(charges, debut, fin):
    """Charges non récupérables saisies sans pièce, rangées par date de facture (à défaut : de saisie)."""
    return charges.filter(pieces__isnull=True).exclude(HORS_COMPTABLE).filter(
        Q(date_facture__range=(debut, fin)) | Q(date_facture__isnull=True, date_creation__date__range=(debut, fin)))


def contenu(annee, trimestre):
    """Tout ce qui concerne le trimestre, pour le point au comptable."""
    from .calculators import BailCalculator
    from .exceptions import InvalidPeriodError, TarificationNotFoundError
    from .models import Bail, BailTarification, ChargeFiscale, Depense, PieceRecue, Regularisation

    debut, fin = bornes(annee, trimestre)

    factures, documents = [], []
    for piece in _pieces(debut, fin):
        ligne = {
            "piece_id": piece.pk, "date": _date_piece(piece), "immeuble": piece.immeuble.nom if piece.immeuble else None,
            "resume": piece.resultat, "payee_compte_perso": piece.payee_compte_perso,
        }
        if piece.depense_id or piece.charge_fiscale_id:
            ligne.update(fournisseur=piece.fournisseur.nom if piece.fournisseur else None, montant=piece.montant)
            factures.append(ligne)
        else:
            documents.append(ligne)

    sans_piece = [
        {"depense_id": d.pk, "date": d.date, "immeuble": d.immeuble.nom, "libelle": d.libelle, "montant": d.montant,
         "payee_compte_perso": d.payee_compte_perso, "justificatif": bool(d.justificatif)}
        for d in Depense.objects.select_related('immeuble').filter(
            date__range=(debut, fin), pieces__isnull=True).exclude(HORS_COMPTABLE)
    ] + [
        {"charge_fiscale_id": c.pk, "date": c.date_comptable, "immeuble": c.immeuble.nom,
         "libelle": c.libelle or c.get_type_charge_display(), "montant": c.montant,
         "payee_compte_perso": c.payee_compte_perso, "justificatif": bool(c.justificatif)}
        for c in _charges_du_trimestre(ChargeFiscale.objects.select_related('immeuble'), debut, fin)
    ]

    loyers_tva = []
    baux_tva = Bail.objects.filter(soumis_tva=True, date_debut__lte=fin).filter(
        Q(date_fin__isnull=True) | Q(date_fin__gte=debut)).exclude(
        local__immeuble__proprietaire__suivi_comptable=False).select_related('local__immeuble')
    for bail in baux_tva.prefetch_related('occupants', 'tarifications'):
        for periode in _periodes(bail, debut, fin):
            try:
                m = BailCalculator.calculer_montants_periode(bail, periode)
            except (InvalidPeriodError, TarificationNotFoundError) as e:
                loyers_tva.append({"bail_id": bail.pk, "immeuble": bail.local.immeuble.nom, "erreur": str(e)})
                continue
            loyers_tva.append({
                "bail_id": bail.pk, "immeuble": bail.local.immeuble.nom, "porte": bail.local.numero_porte,
                "locataire": _locataires(bail), "du": m['debut'], "au": m['fin'],
                "hors_taxe": m['loyer_hc'] + m['charges'] + m['taxes'], "tva": m['montant_tva'], "ttc": m['total'],
            })

    nouveaux_loyers = [
        {"bail_id": t.bail_id, "immeuble": t.bail.local.immeuble.nom, "porte": t.bail.local.numero_porte,
         "locataire": _locataires(t.bail), "depuis": t.date_debut, "loyer_hc": t.loyer_hc, "charges": t.charges,
         "total": t.loyer_hc + t.charges + t.taxes, "motif": t.reason or None}
        for t in BailTarification.objects.select_related('bail__local__immeuble').prefetch_related(
            'bail__occupants').filter(date_debut__range=(debut, fin)).exclude(
            bail__local__immeuble__proprietaire__suivi_comptable=False).order_by('date_debut')
    ]
    regularisations = [
        {"bail_id": r.bail_id, "immeuble": r.bail.local.immeuble.nom, "porte": r.bail.local.numero_porte,
         "locataire": _locataires(r.bail), "periode": [r.date_debut, r.date_fin], "solde": r.solde,
         "tva": r.montant_tva, "payee": r.payee}
        for r in Regularisation.objects.select_related('bail__local__immeuble').prefetch_related(
            'bail__occupants').filter(date_creation__date__range=(debut, fin)).exclude(
            bail__local__immeuble__proprietaire__suivi_comptable=False)
    ]
    return {
        "trimestre": cle(annee, trimestre), "du": debut, "au": fin,
        "factures": factures, "documents": documents, "depenses_et_charges_sans_piece": sans_piece,
        "loyers_soumis_tva": loyers_tva,
        "total_tva_collectee": (sum((l["tva"] for l in loyers_tva if "tva" in l), Decimal('0'))
                                + sum((r["tva"] for r in regularisations), Decimal('0'))),
        "nouveaux_loyers": nouveaux_loyers, "regularisations": regularisations,
        "pieces_pas_encore_traitees": PieceRecue.objects.filter(statut='A_TRAITER').count(),
    }


def _periodes(bail, debut, fin):
    """Débuts des périodes de paiement du bail (mois, ou trimestres comptés depuis
    l'entrée) qui commencent dans le trimestre."""
    from dateutil.relativedelta import relativedelta

    pas = relativedelta(months=3 if bail.frequence_paiement == 'TRIMESTRIEL' else 1)
    periode = datetime.date(bail.date_debut.year, bail.date_debut.month, 1)
    while periode <= fin:
        if periode >= debut:
            yield periode
        periode += pas


def _nombre(montant):
    """420 -> « 420 », 420.5 -> « 420,50 » (comme dans les e-mails habituels)."""
    montant = Decimal(montant)
    if montant == montant.to_integral_value():
        return str(int(montant))
    return f"{montant:.2f}".replace('.', ',')


def brouillon(donnees, signature=''):
    """Objet et texte de l'e-mail au comptable, sur le modèle habituel."""
    annee, trimestre = int(donnees['trimestre'][:4]), int(donnees['trimestre'][-1])
    lignes = []
    if donnees['documents']:
        lignes.append("- relevés de compte et autres documents du trimestre")
    for f in donnees['factures']:
        texte = f"- facture {f['fournisseur'] or ''}".rstrip()
        if f['montant'] is not None:
            texte += f" : {_euros(f['montant'])}"
        if f['payee_compte_perso']:
            texte += " (payée par compte perso)"
        lignes.append(texte)
    for d in donnees['depenses_et_charges_sans_piece']:
        texte = f"- {d['libelle']} : {_euros(d['montant'])}"
        if d['payee_compte_perso']:
            texte += " (payée par compte perso)"
        lignes.append(texte)
    immeubles_tva = sorted({l['immeuble'] for l in donnees['loyers_soumis_tva'] if 'tva' in l})
    for nom in immeubles_tva:
        lignes.append(f"- avis d'échéance du loyer {nom} du T{trimestre} {annee}")

    informations = []
    if donnees['regularisations']:
        informations.append("Régularisations de charges effectuées :")
        informations += [f"- {r['immeuble']} porte {r['porte']} ({r['locataire']}) : solde {_euros(r['solde'])}"
                         + (f" dont TVA {_euros(r['tva'])}" if r.get('tva') else "")
                         for r in donnees['regularisations']]
    if donnees['nouveaux_loyers']:
        informations.append("Nouveaux montants de loyers et charges :")
        informations += [f"- {n['immeuble']} porte {n['porte']} {n['locataire']} : {_nombre(n['loyer_hc'])} + "
                         f"{_nombre(n['charges'])} = {_euros(n['total'])} (depuis le {n['depuis']:%d/%m/%Y})"
                         for n in donnees['nouveaux_loyers']]

    texte = "Bonjour,\n\nJ'ai déposé sur i-Dépôt les documents ci-dessous :\n" + "\n".join(lignes or ["- (aucun)"])
    if informations:
        texte += "\n\nPour information :\n" + "\n".join(informations)
    texte += "\n\nCordialement,\n\n" + (signature or "")
    return {"objet": f"TVA {ordinal(trimestre)} trimestre {annee}", "texte": texte.rstrip() + "\n"}


# --------------------------------------------------------------------------- fichiers

def _nom_sur(nom):
    return "".join('_' if c in '\\/:*?"<>|' else c for c in nom).strip(' .') or 'document'


def fichiers(annee, trimestre):
    """(nom dans le ZIP, contenu) de tous les justificatifs du trimestre."""
    from . import documents, pieces
    from .models import ChargeFiscale, Depense

    debut, fin = bornes(annee, trimestre)
    resultat, deja = [], set()

    def ajouter(dossier, nom, contenu):
        nom = f"{dossier}/{_nom_sur(nom)}"
        base, extension = os.path.splitext(nom)
        numero = 2
        while nom in deja:
            nom = f"{base}-{numero}{extension}"
            numero += 1
        deja.add(nom)
        resultat.append((nom, contenu))

    for piece in _pieces(debut, fin):
        try:
            contenu_piece = pieces.lire_contenu(piece)
        except OSError:
            journal.warning("Pièce %s introuvable sur le disque", piece.pk)
            continue
        if piece.fournisseur and piece.montant is not None:
            nom = pieces.nom_archive(piece, _date_piece(piece), piece.fournisseur.nom, '', piece.montant)
            ajouter("Factures", nom, contenu_piece)
        else:
            ajouter("Documents", f"{_date_piece(piece):%Y-%m-%d} {piece.nom_origine}", contenu_piece)

    for objet in list(Depense.objects.filter(date__range=(debut, fin), pieces__isnull=True).exclude(HORS_COMPTABLE)) + list(
            _charges_du_trimestre(ChargeFiscale.objects.all(), debut, fin)):
        if objet.justificatif:
            try:
                with objet.justificatif.open('rb') as f:
                    ajouter("Factures", os.path.basename(objet.justificatif.name), f.read())
            except OSError:
                journal.warning("Justificatif introuvable : %s", objet.justificatif.name)

    for ligne in contenu(annee, trimestre)['loyers_soumis_tva']:
        if 'tva' not in ligne:
            continue
        try:
            doc = documents.produire_document({'type': 'avis_echeance', 'bail_id': ligne['bail_id'],
                                               'mois': [ligne['du'].replace(day=1).strftime('%Y-%m')]})
        except documents.ErreurDocument as e:
            journal.warning("Avis d'échéance impossible : %s", e)
            continue
        ajouter("Avis d'échéance", doc['nom_fichier'], doc['pdf'])
    return resultat


def fichier_zip(annee, trimestre, signature=''):
    sortie = io.BytesIO()
    with zipfile.ZipFile(sortie, 'w', zipfile.ZIP_DEFLATED) as archive:
        for nom, contenu_fichier in fichiers(annee, trimestre):
            archive.writestr(nom, contenu_fichier)
        texte = brouillon(contenu(annee, trimestre), signature)
        archive.writestr("Point trimestriel.txt", f"{texte['objet']}\n\n{texte['texte']}")
    return sortie.getvalue()


def jeton(annee, trimestre):
    return signing.dumps({'a': annee, 't': trimestre}, salt=SEL_LIEN, compress=True)


def depuis_jeton(valeur):
    try:
        donnees = signing.loads(valeur, salt=SEL_LIEN, max_age=DUREE_LIEN)
    except signing.BadSignature:
        raise ErreurComptable("Lien invalide ou expiré.")
    return donnees['a'], donnees['t']
