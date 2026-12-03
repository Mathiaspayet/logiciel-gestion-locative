"""
Biens en copropriété : relevés du syndic, part locative et aide à la déclaration 2044.

Le syndic envoie des appels de provisions (en général un par trimestre), parfois
des appels de travaux, et une fois par an le SOLDE de l'exercice précédent
(régularisation : charges réelles - provisions appelées). Chaque ligne est un
ReleveCopropriete, découpé ici en trois fiches tenues à jour :

- part locative  -> Depense à répartir (clé de répartition, période du relevé) :
                    elle entre dans la régularisation des charges du locataire ;
- fonds travaux  -> ChargeFiscale « FONDS_TRAVAUX » (suivi à part) ;
- le reste       -> ChargeFiscale « FRAIS_COPROPRIETE » (charge du propriétaire).

Part locative d'un solde d'exercice = total locatif RÉEL de l'exercice (décompte
annuel du syndic) - parts locatives des appels de cet exercice. Ainsi, sur un
exercice soldé, la somme des dépenses réparties est exactement le locatif réel.
Sans le total réel, le solde est partagé dans la même proportion que les appels
(estimation, signalée).

Aide à la déclaration n° 2044 (revenus fonciers au réel) — d'après la notice :
- ligne 229 : provisions payées au syndic dans l'année, en totalité (récupérables
  ou non), complément de charges payé (solde à payer) compris ;
- ligne 230 : régularisation des provisions déduites l'année précédente, une fois
  les comptes arrêtés = charges récupérables sur le locataire + charges non
  déductibles + excédent de provisions (solde en faveur du copropriétaire).
Le fonds de travaux (loi Alur) est présenté À PART et n'est pas compté ligne 229 :
il n'est en principe déductible que lorsque le syndic l'utilise pour des travaux
déductibles. Ces règles sont à vérifier avec la notice de l'année.
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import (
    ChargeFiscale, CleRepartition, Depense, QuotePart, ReleveCopropriete, fichier_encore_utilise,
)

ZERO = Decimal('0')
CENTIME = Decimal('0.01')
NOM_CLE = "Charges de copropriété"

_en_cours = set()  # immeubles en cours de synchronisation (évite la récursion des signaux)


def _dans(releve, solde):
    """La période du relevé est comprise dans l'exercice du solde."""
    return solde.date_debut <= releve.date_debut and releve.date_fin <= solde.date_fin


def cle_par_defaut(immeuble, creer=True):
    """Clé qui répartit la part locative : celle nommée « Charges de copropriété » ; pour un bien
    d'un seul local, elle est créée (ce local en supporte 100 %). Sinon None : il faut choisir."""
    cle = immeuble.cles_repartition.filter(nom=NOM_CLE).first()
    if cle or not creer:
        return cle
    locaux = list(immeuble.locaux.all())
    if len(locaux) != 1:
        return None
    cle = CleRepartition.objects.create(immeuble=immeuble, nom=NOM_CLE)
    QuotePart.objects.create(cle=cle, local=locaux[0], valeur=Decimal('1'))
    return cle


def parts_locatives(releves):
    """{pk du relevé: (part locative, estimée ?)} — calculée pour les soldes d'exercice."""
    appels = [r for r in releves if r.nature != 'SOLDE']
    parts = {r.pk: (r.part_locative, False) for r in appels}
    for solde in (r for r in releves if r.nature == 'SOLDE'):
        de_l_exercice = [r for r in appels if _dans(r, solde)]
        deja = sum((r.part_locative for r in de_l_exercice), ZERO)
        if solde.locatif_reel_exercice is not None:
            parts[solde.pk] = (solde.locatif_reel_exercice - deja, False)
        else:
            # Estimation : même proportion locative que les appels de l'exercice (hors fonds de travaux)
            base = sum((r.montant - r.fonds_travaux for r in de_l_exercice), ZERO)
            part = (solde.montant * deja / base).quantize(CENTIME, rounding=ROUND_HALF_UP) if base else ZERO
            parts[solde.pk] = (part, True)
    return parts


def _fiche(releve, champ, modele, montant, valeurs):
    """Crée, met à jour ou supprime une des trois fiches d'un relevé."""
    fiche = getattr(releve, champ)
    if montant == 0:
        if fiche is not None:
            ReleveCopropriete.objects.filter(pk=releve.pk).update(**{champ: None})
            fiche.delete()
        return None
    if fiche is None:
        fiche = modele()
    for nom, valeur in valeurs.items():
        setattr(fiche, nom, valeur)
    fiche.montant = montant
    fiche.justificatif.name = releve.justificatif.name if releve.justificatif else ''
    fiche.save()
    if getattr(releve, f'{champ}_id') != fiche.pk:
        ReleveCopropriete.objects.filter(pk=releve.pk).update(**{champ: fiche})
    return fiche


def synchroniser(immeuble):
    """Remet à jour les fiches (dépense locative, charges) de tous les relevés de l'immeuble."""
    if immeuble.pk in _en_cours:
        return
    _en_cours.add(immeuble.pk)
    try:
        releves = list(immeuble.releves_copropriete.select_related('depense', 'charge', 'charge_fonds',
                                                                   'cle_repartition'))
        parts = parts_locatives(releves)
        for releve in releves:
            part, _estimee = parts[releve.pk]
            if releve.nature == 'SOLDE' and releve.part_locative != part:
                ReleveCopropriete.objects.filter(pk=releve.pk).update(part_locative=part)
                releve.part_locative = part
            cle = releve.cle_repartition or (cle_par_defaut(immeuble) if part else None)
            libelle = f"Copropriété - {releve.description}"
            _fiche(releve, 'depense', Depense, part, {
                'immeuble': immeuble, 'cle_repartition': cle, 'date': releve.date,
                'libelle': f"{libelle} (part locative)"[:200],
                'date_debut': releve.date_debut, 'date_fin': releve.date_fin})
            _fiche(releve, 'charge', ChargeFiscale, releve.montant - releve.fonds_travaux - part, {
                'immeuble': immeuble, 'type_charge': 'FRAIS_COPROPRIETE', 'date_facture': releve.date,
                # Année de l'exercice (un solde reçu l'année suivante complète les charges de l'exercice)
                'annee': releve.date_fin.year, 'libelle': f"{libelle} (part non récupérable)"[:200]})
            _fiche(releve, 'charge_fonds', ChargeFiscale, releve.fonds_travaux, {
                'immeuble': immeuble, 'type_charge': 'FONDS_TRAVAUX', 'date_facture': releve.date,
                'annee': releve.date.year, 'libelle': f"{libelle} (fonds de travaux)"[:200]})
    finally:
        _en_cours.discard(immeuble.pk)


@receiver(post_save, sender=ReleveCopropriete)
def _apres_enregistrement(sender, instance, **kwargs):
    synchroniser(instance.immeuble)
    instance.relire_les_fiches()


@receiver(post_delete, sender=ReleveCopropriete)
def _apres_suppression(sender, instance, **kwargs):
    for modele, pk in ((Depense, instance.depense_id), (ChargeFiscale, instance.charge_id),
                       (ChargeFiscale, instance.charge_fonds_id)):
        if pk:
            modele.objects.filter(pk=pk).delete()
    if instance.justificatif and not fichier_encore_utilise(instance.justificatif.name, sauf=instance):
        instance.justificatif.delete(save=False)
    synchroniser(instance.immeuble)  # la part locative d'un solde dépend des appels de l'exercice


# --------------------------------------------------------------------------- lecture

def resume(immeuble, annee):
    """Relevés qui concernent l'année (datés de l'année, ou dont la période la touche) et totaux."""
    debut, fin = datetime.date(annee, 1, 1), datetime.date(annee, 12, 31)
    tous = list(immeuble.releves_copropriete.order_by('date', 'pk'))
    estimes = {pk for pk, (_part, estimee) in parts_locatives(tous).items() if estimee}
    lignes = [{'releve': r, 'estime': r.pk in estimes}
              for r in tous if r.date.year == annee or (r.date_debut <= fin and r.date_fin >= debut)]
    de_l_exercice = [l['releve'] for l in lignes if l['releve'].date_fin.year == annee]
    return {
        'lignes': lignes,
        'existe': bool(tous),
        # Charges de l'exercice (appels de l'année + solde de cet exercice, même reçu l'année suivante)
        'exercice': {
            'total': sum((r.montant for r in de_l_exercice), ZERO),
            'locatif': sum((r.part_locative for r in de_l_exercice), ZERO),
            'fonds_travaux': sum((r.fonds_travaux for r in de_l_exercice), ZERO),
            'non_locatif': sum((r.non_locatif for r in de_l_exercice), ZERO),
            'solde_recu': any(r.nature == 'SOLDE' for r in de_l_exercice),
            'solde_estime': any(r.nature == 'SOLDE' and r.pk in estimes for r in de_l_exercice),
        },
    }


def aide_2044(immeuble, annee):
    """Montants à reporter sur la déclaration n° 2044 des revenus de l'année (voir l'en-tête)."""
    tous = list(immeuble.releves_copropriete.order_by('date', 'pk'))
    parts = parts_locatives(tous)
    payes = [r for r in tous if r.date.year == annee]

    # Ligne 229 : provisions payées dans l'année, hors fonds de travaux ; un solde à payer en fait partie
    detail_229 = [{'releve': r, 'montant': r.montant - r.fonds_travaux}
                  for r in payes if r.nature != 'SOLDE' or r.montant > 0]
    # Ligne 230 : exercices dont le solde a été arrêté dans l'année
    detail_230 = []
    for solde in (r for r in payes if r.nature == 'SOLDE'):
        appels = [r for r in tous if r.nature != 'SOLDE' and _dans(r, solde)]
        locatif = sum((r.part_locative for r in appels), ZERO) + parts[solde.pk][0]
        excedent = -solde.montant if solde.montant < 0 else ZERO
        detail_230.append({'solde': solde, 'locatif_reel': locatif, 'excedent': excedent,
                           'montant': locatif + excedent, 'estime': parts[solde.pk][1]})
    return {
        'annee': annee,
        'ligne_229': sum((d['montant'] for d in detail_229), ZERO),
        'detail_229': detail_229,
        'ligne_230': sum((d['montant'] for d in detail_230), ZERO) if detail_230 else None,
        'detail_230': detail_230,
        'fonds_travaux': sum((r.fonds_travaux for r in payes), ZERO),
        'estime': any(d['estime'] for d in detail_230),
    }


def avertissements_regularisation(immeuble, debut, fin):
    """Ce qu'il faut savoir avant de régulariser les charges d'un locataire sur cette période."""
    tous = list(immeuble.releves_copropriete.all())
    soldes = [r for r in tous if r.nature == 'SOLDE']
    concernes = [r for r in tous if r.nature != 'SOLDE' and r.date_debut <= fin and r.date_fin >= debut]
    messages = []
    if any(not any(_dans(r, s) for s in soldes) for r in concernes):
        messages.append(
            "Charges de copropriété provisoires : le solde de l'exercice (régularisation du syndic) n'est "
            "pas encore enregistré pour toute la période. Régénérer ce décompte à sa réception.")
    estimes = {pk for pk, (_part, estimee) in parts_locatives(tous).items() if estimee}
    if any(s.pk in estimes and s.date_debut <= fin and s.date_fin >= debut for s in soldes):
        messages.append(
            "Part locative du solde de copropriété estimée : indiquer le total locatif réel du décompte "
            "annuel du syndic dans le relevé de solde.")
    return messages
