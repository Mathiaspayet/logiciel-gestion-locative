"""
Production des documents PDF à partir d'une simple description (dictionnaire).

Utilisé par :
- les pages de l'application (onglet Documents d'un bail, core/views.py) ;
- l'outil « preparer_document » du connecteur Claude (mcp_outils.py) ;
- l'envoi des quittances par e-mail (envois.py) ;
- le lien de téléchargement que Claude donne à l'utilisateur
  (/app/documents/<jeton>/) : le jeton signé contient la description, la page
  refabrique le PDF à la demande. Ce lien n'enregistre jamais rien en base (une
  régularisation n'est enregistrée que par l'outil, et seulement si on le lui
  demande).

conserver() garde une copie du PDF dans la liste « Documents générés » du bail
(modèle DocumentGenere), avec sa description : regenerer() le refait à
l'identique avec les données du moment.
"""
import json
import datetime
from decimal import Decimal, InvalidOperation

from django.core import signing
from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

from .calculators import BailCalculator
from .exceptions import InvalidPeriodError, TarificationNotFoundError
from .models import Bail
from .pdf_generator import PDFGenerator

TYPES = ('quittance', 'avis_echeance', 'regularisation', 'revision_loyer')
# Le solde de tout compte n'est fabriqué que depuis l'application (pas par Claude).
TYPES_CONSERVES = TYPES + ('solde_tout_compte',)
SEL_LIEN = 'gestion-locative.document'
DUREE_LIEN = datetime.timedelta(days=7)

PREFIXES = {
    'quittance': 'Quittance',
    'avis_echeance': 'Avis echeance',
    'regularisation': 'Regularisation charges',
    'revision_loyer': 'Revision loyer',
    'solde_tout_compte': 'Solde tout compte',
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
        dict: pdf (bytes), nom_fichier, bail, resume (montants lisibles),
        date_document (date qui range le document dans les archives : début de
        la première période, fin d'une régularisation, date de sortie ou
        d'application d'une révision)
    Raises:
        ErreurDocument
    """
    type_document = params.get('type')
    if type_document not in TYPES_CONSERVES:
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
            date_document = debuts[0]

        elif type_document == 'regularisation':
            date_debut = _date(params.get('date_debut'), 'date_debut')
            date_fin = _date(params.get('date_fin'), 'date_fin')
            if date_fin < date_debut:
                raise ErreurDocument("date_fin doit suivre date_debut.")
            if bail.type_charges == 'FORFAIT':
                raise ErreurDocument(
                    "Ce bail est au forfait de charges : il n'y a pas de régularisation (le forfait est "
                    "définitif). Pour régulariser, passer le bail en « provision sur charges ».")
            pdf = generateur.generer_regularisation(date_debut, date_fin, enregistrer_regularisation)
            resultat = generateur.resultat_regularisation
            resume = {
                'du': date_debut.isoformat(), 'au': date_fin.isoformat(),
                'depenses_reelles': _montant(resultat['total_reel']),
                'provisions_versees': _montant(resultat['provisions']),
                'dont_tva': _montant(resultat['tva']),
                'dont_provisions_charges': _montant(resultat['provisions_charges']),
                'dont_provisions_taxes': _montant(resultat['provisions_taxes']),
                'solde': _montant(resultat['solde']),
                'sens': 'le locataire doit payer' if resultat['solde'] > 0 else 'à rembourser au locataire',
                'enregistree_dans_l_historique': enregistrer_regularisation,
            }
            attention = list(resultat.get('avertissements', []))
            modifie = getattr(generateur, 'solde_regle_modifie', None)
            if modifie:
                attention.insert(0, (
                    f"Cette régularisation était marquée payée avec un solde de {_montant(modifie[0])} € ; "
                    f"le nouveau solde est {_montant(modifie[1])} € : l'écart reste à régler (noté dans la fiche)."))
            if attention:
                resume['attention'] = ' '.join(attention)
            etiquette = f"{date_debut.isoformat()}_{date_fin.isoformat()}"
            date_document = date_fin

        elif type_document == 'solde_tout_compte':
            date_sortie = _date(params.get('date_sortie'), 'date_sortie')
            try:
                retenues = Decimal(str(params.get('montant_retenues') or 0))
            except InvalidOperation:
                raise ErreurDocument("montant_retenues : nombre attendu.")
            statut = str(params.get('statut_loyer') or '')
            description = str(params.get('desc_retenues') or '')
            pdf = generateur.generer_solde_tout_compte(date_sortie, statut, float(retenues), description)
            calcul = generateur.resultat_solde
            resume = {'date_sortie': date_sortie.isoformat(), 'statut_loyer': statut,
                      'retenues': _montant(retenues), 'motif_retenues': description,
                      'du_jusqu_a_la_sortie': _montant(calcul['du_jusqu_a_la_sortie']),
                      'impact_derniere_periode': _montant(calcul['impact_derniere_periode']),
                      'solde': _montant(calcul['solde'])}
            etiquette = date_sortie.isoformat()
            date_document = date_sortie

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
            date_document = date_application

    except (TarificationNotFoundError, InvalidPeriodError, ValueError) as erreur:
        raise ErreurDocument(str(erreur))

    return {
        'pdf': pdf,
        'nom_fichier': f"{PREFIXES[type_document]} {porte} {etiquette}.pdf",
        'bail': bail,
        'resume': resume,
        'date_document': date_document,
    }


def jeton_de_lien(params):
    """Jeton signé (infalsifiable) décrivant le document, pour un lien de téléchargement."""
    return signing.dumps(params, salt=SEL_LIEN)


def params_du_jeton(jeton):
    """Description du document, si le jeton est authentique et a moins de 7 jours."""
    return signing.loads(jeton, salt=SEL_LIEN, max_age=DUREE_LIEN)


# --------------------------------------------------------------------------- copies conservées

def _jour(iso):
    return datetime.date.fromisoformat(iso).strftime('%d/%m/%Y')


def _cle_et_libelle(params, resume):
    """Identité du document (un seul par bail et par clé) et intitulé lisible."""
    type_document = params['type']
    if type_document in ('quittance', 'avis_echeance'):
        mois = sorted({str(m)[:7] for m in params.get('mois') or []})
        periodes = resume.get('periodes') or []
        nom = 'Quittance' if type_document == 'quittance' else "Avis d'échéance"
        libelle = nom
        if periodes:
            libelle = f"{nom} du {_jour(periodes[0]['du'])} au {_jour(periodes[-1]['au'])}"
        return f"{type_document}:{','.join(mois)}", libelle
    if type_document == 'regularisation':
        return (f"regularisation:{params['date_debut']}_{params['date_fin']}",
                f"Régularisation des charges du {_jour(params['date_debut'])} au {_jour(params['date_fin'])}")
    if type_document == 'revision_loyer':
        return (f"revision_loyer:{params['date_application']}",
                f"Révision du loyer au {_jour(params['date_application'])}")
    return (f"solde_tout_compte:{params['date_sortie']}",
            f"Solde de tout compte au {_jour(params['date_sortie'])}")


def _en_json(valeur):
    """Copie sans Decimal ni date, enregistrable dans un champ JSON."""
    return json.loads(json.dumps(valeur, cls=DjangoJSONEncoder))


def conserver(params, document, source='APPLICATION'):
    """Garde une copie du PDF produit dans la liste « Documents générés » du bail.

    Le même document (même bail, même type, mêmes périodes ou dates) remplace
    l'ancienne copie au lieu de s'ajouter à la liste.

    Args:
        params: description donnée à produire_document (dates au format AAAA-MM-JJ) ;
            pour une régularisation, 'enregistrer_regularisation' dit si elle va
            dans l'historique du bail (repris quand on la regénère).
        document: résultat de produire_document
        source: 'APPLICATION', 'CLAUDE' ou 'EMAIL'
    Returns:
        DocumentGenere
    """
    from .models import DocumentGenere

    params = _en_json(params)
    cle, libelle = _cle_et_libelle(params, document['resume'])
    copie = (DocumentGenere.objects.filter(bail=document['bail'], cle=cle).first()
             or DocumentGenere(bail=document['bail'], cle=cle))
    ancien_fichier = copie.fichier.name if copie.pk and copie.fichier else None
    copie.type_document = params['type']
    copie.libelle = libelle
    copie.params = params
    copie.resume = _en_json(document['resume'])
    copie.source = source
    copie.genere_le = timezone.now()
    copie.fichier.save(document['nom_fichier'], ContentFile(document['pdf']), save=False)
    copie.save()
    if ancien_fichier and ancien_fichier != copie.fichier.name:
        copie.fichier.storage.delete(ancien_fichier)  # notre propre copie précédente
    return copie


def regenerer(copie):
    """Refait un document conservé avec les données du moment.

    Returns:
        tuple (DocumentGenere, montants_modifies)
    Raises:
        ErreurDocument (la copie existante est alors gardée telle quelle)
    """
    params = copie.params
    document = produire_document(
        params, enregistrer_regularisation=bool(params.get('enregistrer_regularisation')))
    avant = copie.resume
    copie = conserver(params, document, source=copie.source)
    return copie, avant != copie.resume
