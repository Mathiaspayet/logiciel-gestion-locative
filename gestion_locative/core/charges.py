"""
Charges d'un immeuble sur une année : les dépenses saisies, leurs totaux par
clé de répartition, et la part de chaque local.

La part d'un local est celle de sa quote-part dans la clé de la dépense
(montant x quote-part du local / total des quote-parts de la clé), comme dans
la régularisation. La régularisation d'un bail applique EN PLUS la période
couverte par chaque facture et le temps de présence du locataire : les montants
d'ici sont ceux du local, pas d'un locataire.

Une dépense sans clé, ou dont la clé n'a aucune quote-part (par exemple l'eau,
refacturée au relevé de compteur), n'est répartie entre aucun local : elle est
comptée à part (« non répartie »).
"""
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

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
        if total_cle:
            for local_id, valeur in quote_parts[cle.pk].items():
                parts[local_id] = _arrondi(depense.montant * valeur / total_cle)
                depenses_par_local[local_id] += parts[local_id]
        else:
            total_non_reparti += depense.montant

        groupe = par_cle.setdefault(cle.pk if cle else None, {
            'nom': cle.nom if cle else 'Sans clé', 'montant': ZERO, 'nombre': 0,
            'repartie': bool(total_cle)})
        groupe['montant'] += depense.montant
        groupe['nombre'] += 1

        lignes.append({
            'depense': depense,
            'repartie': bool(total_cle),
            'part_local': parts.get(local.pk, ZERO) if (local and total_cle) else None,
        })

    # Relevés de compteurs de l'année, valorisés au prix unitaire de leur clé
    consommations = []
    conso_par_local = defaultdict(lambda: ZERO)
    releves = Consommation.objects.filter(local__immeuble=immeuble, date_releve__year=annee)
    if local:
        releves = releves.filter(local=local)
    for conso in releves.select_related('local', 'cle_repartition').order_by('-date_releve', '-pk'):
        prix = conso.cle_repartition.prix_unitaire
        montant = _arrondi(conso.quantite * prix) if prix else None
        if montant is not None:
            conso_par_local[conso.local_id] += montant
        consommations.append({'releve': conso, 'montant': montant})

    par_local = [{
        'local': l,
        'depenses': depenses_par_local[l.pk],
        'consommations': conso_par_local[l.pk],
        'total': depenses_par_local[l.pk] + conso_par_local[l.pk],
    } for l in locaux]

    return {
        'lignes': lignes,
        'total': total,
        'total_reparti': total - total_non_reparti,
        'total_non_reparti': total_non_reparti,
        'par_cle': sorted(par_cle.values(), key=lambda g: (g['nom'] == 'Sans clé', g['nom'])),
        'par_local': par_local,
        'consommations': consommations,
        'part_local': ({'depenses': depenses_par_local[local.pk],
                        'consommations': conso_par_local[local.pk],
                        'total': depenses_par_local[local.pk] + conso_par_local[local.pk]}
                       if local else None),
    }
