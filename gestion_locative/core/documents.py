"""
Production des documents PDF à partir d'une simple description (dictionnaire).

Utilisé par :
- l'outil « preparer_document » du connecteur Claude (mcp_outils.py) ;
- le lien de téléchargement que Claude donne à l'utilisateur
  (/app/documents/<jeton>/) : le jeton signé contient la description, la page
  refabrique le PDF à la demande. Rien n'est stocké, et ce lien n'enregistre
  jamais rien en base (une régularisation n'est enregistrée que par l'outil,
  et seulement si on le lui demande).
"""
import datetime
from decimal import Decimal, InvalidOperation

from django.core import signing

from .calculators import BailCalculator
from .exceptions import InvalidPeriodError, TarificationNotFoundError
from .models import Bail
from .pdf_generator import PDFGenerator

TYPES = ('quittance', 'avis_echeance', 'regularisation', 'revision_loyer')
SEL_LIEN = 'gestion-locative.document'
DUREE_LIEN = datetime.timedelta(days=7)

PREFIXES = {
    'quittance': 'Quittance',
    'avis_echeance': 'Avis echeance',
    'regularisation': 'Regularisation charges',
    'revision_loyer': 'Revision loyer',
}


class ErreurDocument(Exception):
    """Demande impossible, expliquée en français."""


def _date(valeur, champ):
    try:
        return datetime.date.fromisoformat(str(valeur))
    except (TypeError, ValueError):
        raise ErreurDocument(f"{champ} : date invalide {valeur!r} (format attendu AAAA-MM-JJ).")


def _mois(valeur):
    try:
        return datetime.datetime.strptime(str(valeur), '%Y-%m').date()
    except ValueError:
        raise ErreurDocument(f"Mois invalide {valeur!r} (format attendu AAAA-MM).")


def _montant(valeur):
    return str(Decimal(valeur).quantize(Decimal('0.01')))


def _bail(bail_id):
    bail = Bail.objects.select_related('local__immeuble__proprietaire').filter(pk=bail_id).first()
    if not bail:
        raise ErreurDocument(f"Bail n° {bail_id} introuvable.")
    return bail


def _debuts_de_periode(bail, mois):
    if not mois:
        raise ErreurDocument("Indiquer au moins un mois (format AAAA-MM).")
    debuts = sorted({_mois(m) for m in mois})
    if bail.frequence_paiement == 'TRIMESTRIEL':
        depart = bail.date_debut.year * 12 + bail.date_debut.month
        for debut in debuts:
            if (debut.year * 12 + debut.month - depart) % 3:
                raise ErreurDocument(
                    "Bail trimestriel : chaque trimestre commence le mois d'entrée du locataire "
                    f"({bail.date_debut.strftime('%m/%Y')}) puis tous les 3 mois. "
                    f"{debut.strftime('%Y-%m')} n'est pas un début de trimestre."
                )
    return debuts


def produire_document(params, enregistrer_regularisation=False):
    """Fabrique le PDF décrit par params.

    Returns:
        dict: pdf (bytes), nom_fichier, bail, resume (montants lisibles)
    Raises:
        ErreurDocument
    """
    type_document = params.get('type')
    if type_document not in TYPES:
        raise ErreurDocument(f"Type de document inconnu : {type_document!r} (attendu : {', '.join(TYPES)}).")
    bail = _bail(params.get('bail_id'))
    generateur = PDFGenerator(bail)
    porte = bail.local.numero_porte

    try:
        if type_document in ('quittance', 'avis_echeance'):
            debuts = _debuts_de_periode(bail, params.get('mois'))
            periodes = []
            for debut in debuts:
                m = BailCalculator.calculer_montants_periode(bail, debut)
                periodes.append({
                    'du': m['debut'].isoformat(), 'au': m['fin'].isoformat(),
                    'loyer_hc': _montant(m['loyer_hc']), 'charges': _montant(m['charges']),
                    'taxes': _montant(m['taxes']), 'tva': _montant(m['montant_tva']),
                    'total': _montant(m['total']), 'au_prorata': m['est_prorata'],
                })
            if type_document == 'quittance':
                pdf = generateur.generer_quittance(debuts)
            else:
                pdf = generateur.generer_avis_echeance(debuts)
            etiquette = debuts[0].strftime('%Y-%m') + (
                f"_{debuts[-1].strftime('%Y-%m')}" if len(debuts) > 1 else '')
            resume = {'periodes': periodes}

        elif type_document == 'regularisation':
            date_debut = _date(params.get('date_debut'), 'date_debut')
            date_fin = _date(params.get('date_fin'), 'date_fin')
            if date_fin < date_debut:
                raise ErreurDocument("date_fin doit suivre date_debut.")
            pdf = generateur.generer_regularisation(date_debut, date_fin, enregistrer_regularisation)
            resultat = generateur.resultat_regularisation
            resume = {
                'du': date_debut.isoformat(), 'au': date_fin.isoformat(),
                'depenses_reelles': _montant(resultat['total_reel']),
                'provisions_versees': _montant(resultat['provisions']),
                'dont_provisions_charges': _montant(resultat['provisions_charges']),
                'dont_provisions_taxes': _montant(resultat['provisions_taxes']),
                'solde': _montant(resultat['solde']),
                'sens': 'le locataire doit payer' if resultat['solde'] > 0 else 'à rembourser au locataire',
                'enregistree_dans_l_historique': enregistrer_regularisation,
            }
            etiquette = f"{date_debut.isoformat()}_{date_fin.isoformat()}"

        else:  # revision_loyer
            try:
                nouvel_indice = Decimal(str(params.get('nouvel_indice')))
            except (InvalidOperation, TypeError):
                raise ErreurDocument("nouvel_indice : nombre attendu (ex. 145.47).")
            date_application = _date(params.get('date_application'), 'date_application')
            trimestre = str(params.get('trimestre') or '')
            revision = BailCalculator.calculer_revision_irl(
                bail, nouvel_indice, date_application=date_application)
            pdf = generateur.generer_revision_loyer(
                nouvel_indice, trimestre, date_application, revision['ancien_indice'])
            resume = {
                'ancien_loyer_hc': _montant(revision['ancien_loyer']),
                'nouveau_loyer_hc': _montant(revision['nouveau_loyer']),
                'variation_pct': round(revision['variation_pct'], 2),
                'ancien_indice': str(revision['ancien_indice']),
                'nouvel_indice': str(revision['nouvel_indice']),
                'a_compter_du': date_application.isoformat(),
                'note': "Courrier seulement : la nouvelle tarification n'est pas enregistrée dans l'application.",
            }
            etiquette = date_application.isoformat()

    except (TarificationNotFoundError, InvalidPeriodError, ValueError) as erreur:
        raise ErreurDocument(str(erreur))

    return {
        'pdf': pdf,
        'nom_fichier': f"{PREFIXES[type_document]} {porte} {etiquette}.pdf",
        'bail': bail,
        'resume': resume,
    }


def jeton_de_lien(params):
    """Jeton signé (infalsifiable) décrivant le document, pour un lien de téléchargement."""
    return signing.dumps(params, salt=SEL_LIEN)


def params_du_jeton(jeton):
    """Description du document, si le jeton est authentique et a moins de 7 jours."""
    return signing.loads(jeton, salt=SEL_LIEN, max_age=DUREE_LIEN)
