"""
Charges d'un immeuble sur une année : les dépenses saisies, leurs totaux par
clé de répartition, et la part de chaque local.

La part d'un local est celle de sa quote-part dans la clé de la dépense
(montant x quote-part du local / total des quote-parts de la clé), comme dans
la régularisation. La régularisation d'un bail applique EN PLUS la période
couverte par chaque facture et le temps de présence du locataire : les montants
d'ici sont ceux du local, pas d'un locataire.

Une dépense sans clé, ou dont la clé n'a aucune quote-part, n'est répartie
entre aucun local : elle est comptée à part (« non répartie »). Exception :
les factures d'eau qui portent leurs m³ (core/eau.py) sont réparties par les
compteurs, au prix réel du m³ (reste du compteur général au local choisi).
"""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

import datetime

from django.db.models import Q

from . import eau
from .models import Consommation, QuotePart

CENTIME = Decimal('0.01')
ZERO = Decimal('0')


def _arrondi(montant):
    return montant.quantize(CENTIME, rounding=ROUND_HALF_UP)


def annees_disponibles(immeuble, aujourd_hui):
    """Années qui ont des dépenses ou des relevés, plus l'année en cours (la plus récente d'abord)."""
    annees = {aujourd_hui.year}
    annees.update(d.year for d in immeuble.depenses.dates('date', 'year'))
    annees.update(d.year for d in Consommation.objects.filter(
        local__immeuble=immeuble).dates('date_releve', 'year'))
    return sorted(annees, reverse=True)


def charges_de_l_annee(immeuble, annee, local=None):
    """Dépenses de l'année (par date de facture) et leur répartition entre les locaux.

    Args:
        immeuble: Immeuble
        annee: int
        local: Local de l'immeuble, pour avoir sa part sur chaque ligne (facultatif)

    Returns:
        dict : lignes (dépense + part du local choisi), total, total_reparti,
        total_non_reparti, par_cle, par_local, consommations (du local choisi,
        ou de tous les locaux), part_local (total du local choisi).
    """
    depenses = list(immeuble.depenses.filter(date__year=annee)
                    .select_related('cle_repartition').order_by('-date', '-pk'))
    locaux = sorted(immeuble.locaux.all(), key=lambda l: (l.etage, l.numero_porte))

    # Eau au compteur réel : calcul de l'année par clé
    debut_annee, fin_annee = datetime.date(annee, 1, 1), datetime.date(annee, 12, 31)
    calculs_eau = {cle.pk: eau.CalculEau(cle, debut_annee, fin_annee)
                   for cle in immeuble.cles_repartition.filter(mode_repartition='CONSOMMATION')
                   if eau.utilise_le_compteur_reel(cle)}

    quote_parts = defaultdict(dict)  # clé -> {local: valeur}
    for qp in QuotePart.objects.filter(cle__immeuble=immeuble):
        quote_parts[qp.cle_id][qp.local_id] = qp.valeur
    totaux_cles = {cle_id: sum(valeurs.values()) for cle_id, valeurs in quote_parts.items()}

    lignes, par_cle = [], {}
    depenses_par_local = defaultdict(lambda: ZERO)
    total = total_non_reparti = ZERO
    for depense in depenses:
        total += depense.montant
        cle = depense.cle_repartition
        total_cle = totaux_cles.get(cle.pk) if cle else None
        parts = {}
        # Une facture d'eau sans ses m³ n'entre pas dans le calcul au compteur : elle reste « non répartie »
        au_compteur = bool(cle and cle.pk in calculs_eau and depense.volume_m3 is not None)
        if au_compteur:
            pass  # réparti par les compteurs (plus bas)
        elif total_cle:
            for local_id, valeur in quote_parts[cle.pk].items():
                parts[local_id] = _arrondi(depense.montant * valeur / total_cle)
                depenses_par_local[local_id] += parts[local_id]
        else:
            total_non_reparti += depense.montant

        groupe = par_cle.setdefault(cle.pk if cle else None, {
            'nom': cle.nom if cle else 'Sans clé', 'montant': ZERO, 'nombre': 0,
            'repartie': bool(total_cle) or au_compteur, 'au_compteur': au_compteur})
        groupe['montant'] += depense.montant
        groupe['nombre'] += 1

        lignes.append({
            'depense': depense,
            'repartie': bool(total_cle) or au_compteur,
            'au_compteur': au_compteur,
            'part_local': parts.get(local.pk, ZERO) if (local and total_cle and not au_compteur) else None,
        })

    # Relevés de compteurs de l'année, valorisés au prix unitaire de leur clé
    consommations = []
    conso_par_local = defaultdict(lambda: ZERO)
    # Relevés de l'année, ou dont la période (début -> relevé) touche l'année
    releves = Consommation.objects.filter(local__immeuble=immeuble).filter(
        Q(date_releve__year=annee) | Q(date_debut__lte=fin_annee, date_releve__gte=debut_annee))
    if local:
        releves = releves.filter(local=local)
    for conso in releves.select_related('local', 'cle_repartition').order_by('-date_releve', '-pk'):
        if conso.cle_repartition_id in calculs_eau:
            # Valorisé au prix réel, sur les jours de l'année (voir calculs_eau)
            consommations.append({'releve': conso, 'montant': None, 'au_prix_reel': True})
            continue
        prix = conso.cle_repartition.prix_unitaire
        jours = duree = 1
        if conso.date_debut:
            # Comme la régularisation : seule la part des jours du relevé dans l'année
            duree = max((conso.date_releve - conso.date_debut).days + 1, 1)
            jours = max((min(conso.date_releve, fin_annee) - max(conso.date_debut, debut_annee)).days + 1, 0)
        # Numérateur exact, une seule division, un seul arrondi
        montant = _arrondi(conso.quantite * jours * prix / duree) if prix else None
        if montant is not None:
            conso_par_local[conso.local_id] += montant
        consommations.append({'releve': conso, 'montant': montant})
    for calcul in calculs_eau.values():
        for l in locaux:
            for _libelle, _m3, montant in calcul.part_du_local(l):
                conso_par_local[l.pk] += montant or ZERO

    par_local = [{
        'local': l,
        'depenses': depenses_par_local[l.pk],
        'consommations': conso_par_local[l.pk],
        'total': depenses_par_local[l.pk] + conso_par_local[l.pk],
    } for l in locaux]

    # Charges non récupérables (payées par le propriétaire) de l'année fiscale
    non_recuperables = list(immeuble.charges_fiscales.filter(annee=annee).order_by('date_facture', 'pk'))

    return {
        'non_recuperables': non_recuperables,
        'total_non_recuperable': sum((c.montant for c in non_recuperables), ZERO),
        'lignes': lignes,
        'total': total,
        'total_reparti': total - total_non_reparti,
        'total_non_reparti': total_non_reparti,
        'par_cle': sorted(par_cle.values(), key=lambda g: (g['nom'] == 'Sans clé', g['nom'])),
        'par_local': par_local,
        'consommations': consommations,
        'eau': list(calculs_eau.values()),
        'part_local': ({'depenses': depenses_par_local[local.pk],
                        'consommations': conso_par_local[local.pk],
                        'total': depenses_par_local[local.pk] + conso_par_local[local.pk]}
                       if local else None),
    }
