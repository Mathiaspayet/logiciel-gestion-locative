"""
Outils proposés à Claude par le serveur MCP (voir mcp.py et docs/MCP.md).

Même mécanique que l'appli Menus famille : chaque outil est une fonction
décorée par @outil. Le décorateur décrit l'outil à Claude (nom, explication,
paramètres) ; la fonction fait le travail et renvoie un dictionnaire, transmis
à Claude en JSON. Une ErreurOutil est renvoyée à Claude comme message
d'erreur : il peut corriger sa demande et réessayer.

Rien de personnel ici (dépôt public) : les textes sont génériques, les
données viennent de la base.
"""
import base64
import contextvars
import datetime
import json
import logging
import os
from decimal import Decimal
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import archives, documents, pieces, rangement
from .calculators import BailCalculator
from .models import (
    Bail, ChargeFiscale, CleRepartition, Depense, EcheanceCredit, EnvoiEmail, Fournisseur, Immeuble,
    PieceRecue, Regularisation, Reglages, ReleveCopropriete,
)
from .patrimoine_calculators import (
    FiscaliteCalculator, PatrimoineCalculator, RatiosCalculator, RentabiliteCalculator,
)

journal = logging.getLogger(__name__)

# Adresse publique de l'application (https://...), fixée à chaque appel par
# mcp.py : sert à fabriquer les liens de téléchargement donnés à Claude.
URL_BASE = contextvars.ContextVar('url_base', default='')


class ErreurOutil(Exception):
    """Erreur expliquée à Claude (en français), qui peut corriger sa demande."""


class OutilInconnu(Exception):
    pass


class AvecImages:
    """Résultat d'outil accompagné d'images JPEG, que Claude regarde en plus du JSON."""

    def __init__(self, donnees, images):
        self.donnees = donnees
        self.images = images


OUTILS = {}

# Petits raccourcis pour écrire les paramètres attendus (JSON Schema).
ENTIER = {"type": "integer"}
TEXTE = {"type": "string"}
BOOLEEN = {"type": "boolean"}
NOMBRE = {"type": "number"}
DATE = {"type": "string", "description": "Date au format AAAA-MM-JJ."}
TYPE_ARCHIVE = {
    "type": "string", "enum": list(archives.TYPES_ARCHIVE),
    "description": "Dossier de rangement dans les archives, sous l'année du document : "
                   + ", ".join(f"{code} = « {nom} »" for code, nom in archives.TYPES_ARCHIVE.items())
                   + ". Facultatif : déduit automatiquement sinon.",
}


def outil(nom, titre, description, proprietes=None, requis=(), lecture_seule=False, destructif=False):
    def decorer(fonction):
        OUTILS[nom] = ({
            "name": nom,
            "title": titre,
            "description": description,
            "inputSchema": {"type": "object", "properties": proprietes or {}, "required": list(requis),
                            "additionalProperties": False},
            "annotations": {"title": titre, "readOnlyHint": lecture_seule, "destructiveHint": destructif,
                            "openWorldHint": False},
        }, fonction)
        return fonction
    return decorer


def definitions():
    return [definition for definition, _ in OUTILS.values()]


_TYPES = {"string": str, "boolean": bool, "array": list, "object": dict}


def _verifier_arguments(definition, arguments):
    schema = definition["inputSchema"]
    if not isinstance(arguments, dict):
        raise ErreurOutil("Les arguments doivent être un objet JSON.")
    inconnus = set(arguments) - set(schema["properties"])
    if inconnus:
        raise ErreurOutil(f"Paramètre(s) inconnu(s) : {', '.join(sorted(inconnus))}.")
    manquants = [p for p in schema["required"] if arguments.get(p) is None]
    if manquants:
        raise ErreurOutil(f"Paramètre(s) obligatoire(s) manquant(s) : {', '.join(manquants)}.")
    for cle, valeur in arguments.items():
        attendu = schema["properties"][cle].get("type")
        if valeur is None:
            continue
        if isinstance(valeur, bool) and attendu != "boolean":
            ok = False
        elif attendu == "integer":
            ok = isinstance(valeur, int)
        elif attendu == "number":
            ok = isinstance(valeur, (int, float))
        else:
            ok = attendu not in _TYPES or isinstance(valeur, _TYPES[attendu])
        if not ok:
            raise ErreurOutil(f"« {cle} » doit être de type {attendu}.")


def _en_json(objet):
    if isinstance(objet, Decimal):
        return str(objet.quantize(Decimal('0.01')))
    if isinstance(objet, (datetime.date, datetime.datetime)):
        return objet.isoformat()
    raise TypeError(f"Type non convertible : {type(objet).__name__}")


def appeler(nom, arguments, utilisateur, url_base=''):
    """Exécute un outil et renvoie le résultat au format MCP (tools/call)."""
    if nom not in OUTILS:
        raise OutilInconnu(nom)
    definition, fonction = OUTILS[nom]
    URL_BASE.set(url_base)
    try:
        _verifier_arguments(definition, arguments)
        with transaction.atomic():
            resultat = fonction(utilisateur, **{k: v for k, v in arguments.items() if v is not None})
    except ErreurOutil as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception:
        journal.exception("Erreur dans l'outil MCP %s", nom)
        return {"content": [{"type": "text", "text": "Erreur interne de l'application (voir le journal du conteneur)."}],
                "isError": True}
    images = []
    if isinstance(resultat, AvecImages):
        images, resultat = resultat.images, resultat.donnees
    texte = resultat if isinstance(resultat, str) else json.dumps(resultat, ensure_ascii=False, default=_en_json)
    contenu = [{"type": "text", "text": texte}]
    contenu += [{"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(image).decode('ascii')}
                for image in images]
    return {"content": contenu, "isError": False}


# --------------------------------------------------------------------------- aides

def _immeuble(immeuble_id):
    immeuble = Immeuble.objects.select_related('proprietaire').filter(pk=immeuble_id).first()
    if not immeuble:
        raise ErreurOutil(f"Immeuble n° {immeuble_id} introuvable (voir lire_patrimoine).")
    return immeuble


def _bail(bail_id):
    bail = Bail.objects.select_related('local__immeuble__proprietaire').prefetch_related(
        'tarifications', 'occupants', 'regularisations', 'ajustements').filter(pk=bail_id).first()
    if not bail:
        raise ErreurOutil(f"Bail n° {bail_id} introuvable (voir lire_patrimoine ou lire_immeuble).")
    return bail


def _personnes(bail, avec_contact=False):
    personnes = []
    for o in bail.occupants.all():
        p = {"nom": o.nom, "prenom": o.prenom, "role": o.get_role_display()}
        if avec_contact:
            p.update({"email": o.email or None, "telephone": o.telephone or None})
        personnes.append(p)
    return personnes


def _tarif(t):
    if not t:
        return None
    return {
        "id": t.pk, "du": t.date_debut, "au": t.date_fin,
        "loyer_hc": t.loyer_hc, "charges": t.charges, "taxes": t.taxes,
        "indice_reference": str(t.indice_reference) if t.indice_reference else None,
        "trimestre_reference": t.trimestre_reference or None,
        "motif": t.reason or None,
    }


def _bail_resume(bail, aujourd_hui):
    return {
        "id": bail.pk,
        "du": bail.date_debut, "au": bail.date_fin,
        "en_cours": bail.est_en_cours(aujourd_hui),
        "frequence": bail.get_frequence_paiement_display(),
        "tarif_en_vigueur": _tarif(bail.get_tarification_at(aujourd_hui)),
        "occupants": _personnes(bail),
    }


def _url(chemin):
    return f"{URL_BASE.get()}{chemin}"


def _erreur_archives(fonction, *args, **kwargs):
    try:
        return fonction(*args, **kwargs)
    except archives.ErreurArchives as e:
        raise ErreurOutil(str(e))


# --------------------------------------------------------------------------- consultation

@outil(
    "lire_patrimoine", "Vue d'ensemble du patrimoine",
    "Tous les immeubles avec leurs identifiants, propriétaire, valeur, capital restant dû, cash-flow, "
    "et pour chaque local le bail en cours (identifiant, loyer en vigueur, occupants). Point de départ "
    "de toute demande.",
    lecture_seule=True,
)
def lire_patrimoine(utilisateur):
    aujourd_hui = timezone.localdate()
    immeubles = Immeuble.objects.select_related('proprietaire').prefetch_related(
        'locaux__baux__tarifications', 'locaux__baux__occupants', 'credits', 'estimations',
    ).order_by('nom')
    resultat = []
    for immeuble in immeubles:
        locaux = []
        for local in immeuble.locaux.all():
            bail = local.bail_en_cours(aujourd_hui)
            locaux.append({
                "id": local.pk, "porte": local.numero_porte, "type": local.get_type_local_display(),
                "surface_m2": local.surface_m2,
                "bail_en_cours": _bail_resume(bail, aujourd_hui) if bail else None,
            })
        resultat.append({
            "id": immeuble.pk, "nom": immeuble.nom,
            "adresse": f"{immeuble.adresse}, {immeuble.code_postal} {immeuble.ville}",
            "proprietaire": immeuble.proprietaire.nom if immeuble.proprietaire else None,
            "regime_fiscal": immeuble.get_regime_fiscal_display(),
            "valeur_actuelle": PatrimoineCalculator.get_valeur_actuelle(immeuble),
            "capital_restant_du": PatrimoineCalculator.get_capital_restant_du(immeuble),
            "cashflow_mensuel": RentabiliteCalculator.get_cashflow_mensuel(immeuble),
            "dossier_archives": immeuble.dossier_archives or None,
            "locaux": locaux,
        })
    return {"date_du_jour": aujourd_hui, "immeubles": resultat}


@outil(
    "lire_immeuble", "Détail d'un immeuble",
    "Un immeuble : acquisition, indicateurs (surface, prix et loyer au m², ratio d'endettement), locaux "
    "avec TOUS leurs baux (passés, en cours, à venir), crédits, clés de répartition des charges, "
    "dernière estimation et dossier d'archives.",
    {"immeuble_id": ENTIER}, requis=("immeuble_id",), lecture_seule=True,
)
def lire_immeuble(utilisateur, immeuble_id):
    aujourd_hui = timezone.localdate()
    immeuble = _immeuble(immeuble_id)
    indicateurs = RatiosCalculator.get_indicateurs_immeuble(immeuble, aujourd_hui)
    estimation = immeuble.estimations.order_by('-date_estimation').first()
    return {
        "id": immeuble.pk, "nom": immeuble.nom,
        "adresse": f"{immeuble.adresse}, {immeuble.code_postal} {immeuble.ville}",
        "proprietaire": immeuble.proprietaire.nom if immeuble.proprietaire else None,
        "regime_fiscal": immeuble.get_regime_fiscal_display(),
        "acquisition": {
            "date": immeuble.date_achat, "prix_hors_frais": immeuble.prix_achat,
            "frais_notaire": immeuble.frais_notaire, "frais_agence": immeuble.frais_agence,
        },
        "derniere_estimation": {
            "date": estimation.date_estimation, "valeur": estimation.valeur_estimee,
        } if estimation else None,
        "indicateurs": {
            "surface_totale_m2": indicateurs['surface_totale'],
            "loyers_hc_mensuels_en_cours": indicateurs['loyers_hc_mensuels'],
            "mensualites_credits_en_cours": indicateurs['mensualites'],
            "ratio_endettement_pct": indicateurs['ratio_endettement'],
            "loyer_hc_m2_mensuel": indicateurs['loyer_m2_mensuel'],
        },
        "locaux": [
            {
                "id": local.pk, "porte": local.numero_porte, "type": local.get_type_local_display(),
                "etage": local.etage, "surface_m2": local.surface_m2,
                "baux": [_bail_resume(b, aujourd_hui) for b in local.baux.order_by('-date_debut')],
            }
            for local in immeuble.locaux.order_by('numero_porte')
        ],
        "credits": [
            {
                "id": c.pk, "banque": c.nom_banque, "capital": c.capital_emprunte,
                "taux_pct": str(c.taux_interet), "duree_mois": c.duree_mois, "debut": c.date_debut,
                "fin": c.date_fin, "en_cours": c.est_en_cours(aujourd_hui), "mensualite": c.mensualite,
                "origine_mensualite": c.mensualite_et_origine()[1], "recalages": c.recalages.count(),
                "capital_restant_du": c.capital_restant_du,
            }
            for c in immeuble.credits.all()
        ],
        "cles_repartition": [
            {"id": cle.pk, "nom": cle.nom, "mode": cle.get_mode_repartition_display(),
             "prix_unitaire": str(cle.prix_unitaire) if cle.prix_unitaire else None}
            for cle in immeuble.cles_repartition.all()
        ],
        "dossier_archives": immeuble.dossier_archives or None,
    }


@outil(
    "lire_bail", "Détail d'un bail",
    "Un bail : local, dates, fréquence, dépôt de garantie, TVA, occupants avec e-mail et téléphone, "
    "historique complet des tarifications (loyer HC, charges, taxes, indice), régularisations, "
    "ajustements, alertes sur les tarifications et derniers documents générés (copies gardées).",
    {"bail_id": ENTIER}, requis=("bail_id",), lecture_seule=True,
)
def lire_bail(utilisateur, bail_id):
    aujourd_hui = timezone.localdate()
    bail = _bail(bail_id)
    return {
        "id": bail.pk,
        "immeuble": {"id": bail.local.immeuble_id, "nom": bail.local.immeuble.nom},
        "local": {"id": bail.local_id, "porte": bail.local.numero_porte, "type": bail.local.get_type_local_display()},
        "du": bail.date_debut, "au": bail.date_fin,
        "case_actif_cochee": bail.actif, "en_cours": bail.est_en_cours(aujourd_hui),
        "frequence": bail.get_frequence_paiement_display(),
        "type_charges": bail.get_type_charges_display(),
        "depot_garantie": bail.depot_garantie,
        "tva": f"{bail.taux_tva} %" if bail.soumis_tva else None,
        "occupants": _personnes(bail, avec_contact=True),
        "tarif_en_vigueur": _tarif(bail.get_tarification_at(aujourd_hui)),
        "tarifications": [_tarif(t) for t in sorted(bail.tarifications.all(), key=lambda t: t.date_debut)],
        "regularisations": [
            {"id": r.pk, "du": r.date_debut, "au": r.date_fin, "reel": r.montant_reel,
             "provisions": r.montant_provisions, "solde": r.solde, "dont_tva": r.montant_tva, "payee": r.payee,
             "date_paiement": r.date_paiement}
            for r in bail.regularisations.all()
        ],
        "ajustements": [
            {"date": a.date, "libelle": a.libelle, "montant": a.montant} for a in bail.ajustements.all()
        ],
        "alertes": BailCalculator.alertes_tarifications(bail, aujourd_hui),
        "quittance_automatique": bail.quittance_auto,
        "derniers_envois": [_envoi_resume(e) for e in bail.envois.all()[:5]],
        "documents_generes": [
            {"id": d.pk, "type": d.type_document, "libelle": d.libelle, "genere_le": d.genere_le,
             "source": d.get_source_display()}
            for d in bail.documents_generes.all()[:20]
        ],
    }


@outil(
    "lire_finances", "Dépenses, charges et fiscalité d'une année",
    "Pour un immeuble et une année (par défaut l'année en cours) : dépenses enregistrées, charges "
    "fiscales (avec présence d'un justificatif), intérêts et assurance des crédits, et synthèse du "
    "bilan fiscal (loyers, charges déductibles, résultat).",
    {"immeuble_id": ENTIER, "annee": ENTIER}, requis=("immeuble_id",), lecture_seule=True,
)
def lire_finances(utilisateur, immeuble_id, annee=None):
    immeuble = _immeuble(immeuble_id)
    annee = annee or timezone.localdate().year
    if not 1990 <= annee <= 2100:
        raise ErreurOutil("annee : valeur invalide.")
    bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)
    return {
        "immeuble": {"id": immeuble.pk, "nom": immeuble.nom},
        "annee": annee,
        "depenses": [
            {"id": d.pk, "date": d.date, "libelle": d.libelle, "montant": d.montant,
             "cle_repartition": d.cle_repartition.nom if d.cle_repartition else None,
             "justificatif": bool(d.justificatif),
             "periode": [d.date_debut, d.date_fin] if d.date_debut and d.date_fin else None}
            for d in immeuble.depenses.select_related('cle_repartition').filter(date__year=annee).order_by('date')
        ],
        "charges_fiscales": [
            {"id": c.pk, "type": c.get_type_charge_display(), "montant": c.montant,
             "libelle": c.libelle or None, "justificatif": bool(c.justificatif)}
            for c in immeuble.charges_fiscales.filter(annee=annee)
        ],
        "bilan_fiscal": {
            "loyers_bruts_theoriques": bilan['revenus']['loyers_bruts'],
            "charges_deductibles": bilan['charges']['total_charges_deductibles'],
            "interets_emprunts": bilan['charges']['interets_emprunts'],
            "source_interets": bilan['charges']['source_interets'],
            "assurance_emprunt": bilan['charges']['assurance_emprunt'],
            "resultat_foncier": bilan['resultat']['resultat_foncier'],
            "note": "Loyers théoriques (dus d'après les tarifications), pas les loyers encaissés.",
        },
    }


@outil(
    "lire_charges", "Charges d'une année et part de chaque local",
    "Comme l'onglet Charges de l'immeuble : charges non récupérables de l'année (payées par le "
    "propriétaire, pour le bilan fiscal et la comptable), dépenses à répartir datées de l'année, totaux par clé de "
    "répartition, montant non réparti (sans clé, ou clé sans quote-part), et part de chaque local "
    "(quote-part de la clé + relevés de compteurs au prix unitaire). Avec local_id : la part de ce "
    "local sur chaque dépense. La régularisation d'un bail applique en plus la période de chaque "
    "facture et le temps de présence du locataire.",
    {"immeuble_id": ENTIER, "annee": ENTIER, "local_id": ENTIER}, requis=("immeuble_id",),
    lecture_seule=True,
)
def lire_charges(utilisateur, immeuble_id, annee=None, local_id=None):
    from . import charges

    immeuble = _immeuble(immeuble_id)
    annee = annee or timezone.localdate().year
    if not 1990 <= annee <= 2100:
        raise ErreurOutil("annee : valeur invalide.")
    local = None
    if local_id is not None:
        local = immeuble.locaux.filter(pk=local_id).first()
        if local is None:
            raise ErreurOutil(f"Local {local_id} introuvable dans cet immeuble.")
    resultat = charges.charges_de_l_annee(immeuble, annee, local)
    reponse = {
        "immeuble": {"id": immeuble.pk, "nom": immeuble.nom},
        "annee": annee,
        "total_depenses": resultat['total'],
        "total_reparti": resultat['total_reparti'],
        "total_non_reparti": resultat['total_non_reparti'],
        "par_cle": [{"cle": g['nom'], "montant": g['montant'], "nombre": g['nombre'],
                     "repartie": g['repartie']} for g in resultat['par_cle']],
        "par_local": [{"local_id": l['local'].pk, "porte": l['local'].numero_porte,
                       "depenses": l['depenses'], "compteurs": l['consommations'], "total": l['total']}
                      for l in resultat['par_local']],
        "non_recuperables": {
            "total": resultat['total_non_recuperable'],
            "charges": [{"id": c.pk, "date_facture": c.date_facture, "type": c.get_type_charge_display(),
                         "libelle": c.libelle or None, "montant": c.montant, "justificatif": bool(c.justificatif),
                         "payee_compte_perso": c.payee_compte_perso} for c in resultat['non_recuperables']],
        },
    }
    if local:
        reponse["local"] = {"id": local.pk, "porte": local.numero_porte, **resultat['part_local']}
        reponse["depenses"] = [
            {"id": l['depense'].pk, "date": l['depense'].date, "libelle": l['depense'].libelle,
             "montant": l['depense'].montant,
             "cle_repartition": l['depense'].cle_repartition.nom if l['depense'].cle_repartition else None,
             "part_du_local": l['part_local']}
            for l in resultat['lignes']
        ]
        reponse["releves_compteurs"] = [
            {"date": c['releve'].date_releve, "compteur": c['releve'].cle_repartition.nom,
             "quantite": c['releve'].quantite, "montant": c['montant']}
            for c in resultat['consommations']
        ]
    return reponse


@outil(
    "lire_eau", "Eau : prix réel du m³ et part de chaque local",
    "Pour une clé au mode consommation (eau) et une année : factures d'eau (période, m³ du compteur "
    "général, montant, prix du m³), prix réel moyen de l'année (montant ÷ m³, abonnement compris), m³ "
    "et montant de chaque local relevé (consommation étalée jour par jour entre ses relevés, estimée "
    "après le dernier relevé), reste du compteur général (facturé à local_du_reste de la clé) et "
    "alertes : relevé à faire, facture manquante, sous-compteurs supérieurs au compteur général, "
    "fuite possible. Sans cle_id : toutes les clés au mode consommation de l'immeuble.",
    {"immeuble_id": ENTIER, "annee": ENTIER, "cle_id": ENTIER}, requis=("immeuble_id",), lecture_seule=True,
)
def lire_eau(utilisateur, immeuble_id, annee=None, cle_id=None):
    from . import eau

    immeuble = _immeuble(immeuble_id)
    annee = annee or timezone.localdate().year
    if not 1990 <= annee <= 2100:
        raise ErreurOutil("annee : valeur invalide.")
    cles = immeuble.cles_repartition.filter(mode_repartition='CONSOMMATION')
    if cle_id is not None:
        cles = cles.filter(pk=cle_id)
        if not cles:
            raise ErreurOutil(f"Clé {cle_id} introuvable (ou pas au mode consommation) dans cet immeuble.")
    resultat = []
    for cle in cles:
        if not eau.utilise_le_compteur_reel(cle):
            resultat.append({"cle_id": cle.pk, "cle": cle.nom, "prix_reel": False, "prix_fixe": cle.prix_unitaire,
                             "note": "Aucune facture avec ses m³ : relevés valorisés au prix fixe de la clé."})
            continue
        calcul = eau.CalculEau(cle, datetime.date(annee, 1, 1), datetime.date(annee, 12, 31))
        resultat.append({
            "cle_id": cle.pk, "cle": cle.nom, "prix_reel": True,
            "compteur_general_m3": round(calcul.volume_general, 2),
            "montant_factures_annee": round(calcul.cout_total, 2),
            # Le prix du m³ garde 4 décimales (les montants sont arrondis au centime)
            "prix_m3": str(calcul.prix_affiche()) if calcul.prix is not None else None,
            "factures": [{"depense_id": f["depense"].pk, "du": f["depense"].date_debut, "au": f["depense"].date_fin,
                          "m3": f["m3"], "montant": f["montant"], "prix_m3": str(f["prix_m3"]),
                          "m3_dans_l_annee": f["m3_dans_periode"]} for f in calcul.factures],
            "locaux": [{"local_id": l["local"].pk if l["local"] else None,
                        "porte": l["local"].numero_porte if l["local"] else None,
                        "reste_du_compteur_general": l["reste"], "m3": l["m3"], "montant": l["montant"],
                        "jours_estimes": l["jours_estimes"]} for l in calcul.repartition()],
            "alertes": calcul.alertes,
        })
    return {"immeuble": {"id": immeuble.pk, "nom": immeuble.nom}, "annee": annee, "cles": resultat}


@outil(
    "lister_alertes", "Ce qui demande une action",
    "Liste les points à traiter : jours sans tarification, révisions de loyer possibles (tarification "
    "en vigueur depuis plus d'un an avec un indice), locataires sans e-mail, régularisations non "
    "payées, régularisation annuelle des charges à faire, fin de bail proche, biens sans dossier "
    "d'archives, sauvegardes qui ne se font plus, factures reçues à traiter, e-mails non envoyés, point "
    "trimestriel au comptable à envoyer.",
    lecture_seule=True,
)
def lister_alertes(utilisateur):
    aujourd_hui = timezone.localdate()
    alertes = []
    baux = Bail.objects.select_related('local__immeuble').prefetch_related('tarifications', 'occupants')
    for bail in baux:
        en_cours = bail.est_en_cours(aujourd_hui)
        a_venir = bail.actif and bail.date_debut > aujourd_hui
        if not (en_cours or a_venir):
            continue
        reference = {"bail_id": bail.pk, "immeuble": bail.local.immeuble.nom, "porte": bail.local.numero_porte}
        for message in BailCalculator.alertes_tarifications(bail, aujourd_hui):
            alertes.append({**reference, "type": "tarification", "message": message})
        if not en_cours:
            continue
        tarif = bail.get_tarification_at(aujourd_hui)
        if tarif and tarif.indice_reference:
            anniversaire = tarif.date_debut.replace(year=tarif.date_debut.year + 1) \
                if not (tarif.date_debut.month == 2 and tarif.date_debut.day == 29) \
                else datetime.date(tarif.date_debut.year + 1, 2, 28)
            if anniversaire <= aujourd_hui:
                indice = " ".join(filter(None, [str(tarif.indice_reference), tarif.trimestre_reference]))
                alertes.append({**reference, "type": "revision_loyer", "message": (
                    f"Loyer inchangé depuis le {tarif.date_debut.strftime('%d/%m/%Y')} "
                    f"(indice {indice}) : révision possible."
                )})
        if not any(o.email for o in bail.occupants.all() if o.role == 'LOCATAIRE'):
            message = "Aucun e-mail de locataire enregistré."
            if bail.quittance_auto:
                message += " La quittance automatique ne peut pas partir."
            alertes.append({**reference, "type": "contact", "message": message})
        if bail.date_fin and aujourd_hui <= bail.date_fin <= aujourd_hui + datetime.timedelta(days=60):
            alertes.append({**reference, "type": "fin_de_bail", "message": (
                f"Fin du bail le {bail.date_fin:%d/%m/%Y} : état des lieux de sortie, puis dépôt de "
                f"garantie ({bail.depot_garantie} €) à rendre sous un ou deux mois.")})
        annee = aujourd_hui.year - 1
        if (bail.type_charges == 'PROVISION' and bail.date_debut <= datetime.date(annee, 12, 31)
                and Depense.objects.filter(immeuble=bail.local.immeuble, date__year=annee,
                                           cle_repartition__isnull=False).exists()
                and not bail.regularisations.filter(date_fin__gte=datetime.date(annee, 12, 31)).exists()):
            alertes.append({**reference, "type": "regularisation_annuelle", "message": (
                f"Régularisation des charges {annee} à faire (ou à enregistrer si elle est déjà faite).")})

    for regul in Regularisation.objects.select_related('bail__local__immeuble').filter(payee=False):
        alertes.append({
            "bail_id": regul.bail_id, "immeuble": regul.bail.local.immeuble.nom,
            "porte": regul.bail.local.numero_porte, "type": "regularisation",
            "message": (f"Régularisation du {regul.date_debut.strftime('%d/%m/%Y')} au "
                        f"{regul.date_fin.strftime('%d/%m/%Y')} non marquée payée (solde {regul.solde} €)."),
        })
    reglages = Reglages.charger()
    from . import envois
    if not envois.configure(reglages) and Bail.objects.filter(quittance_auto=True, actif=True).exists():
        alertes.append({"type": "email", "message": (
            "Des quittances automatiques sont cochées mais l'envoi d'e-mails n'est pas réglé (page Réglages).")})
    depuis = timezone.now() - datetime.timedelta(days=7)
    for envoi in EnvoiEmail.objects.select_related('bail__local__immeuble').filter(reussi=False, cree_le__gte=depuis):
        # Échec « rattrapé » : la quittance de cette période est bien partie
        # (quel que soit l'ordre des essais), ou, pour un autre e-mail, un
        # envoi du même type a réussi depuis.
        if envoi.bail_id:
            rattrape = EnvoiEmail.objects.filter(
                type_envoi=envoi.type_envoi, bail=envoi.bail, periode=envoi.periode, reussi=True).exists()
        else:
            rattrape = EnvoiEmail.objects.filter(
                type_envoi=envoi.type_envoi, reussi=True, cree_le__gt=envoi.cree_le).exists()
        if not rattrape:
            alertes.append({"type": "email", "message": (
                f"E-mail non envoyé le {timezone.localtime(envoi.cree_le):%d/%m/%Y %H:%M} "
                f"(« {envoi.sujet} ») : {envoi.erreur}")})
    from . import comptable
    annee_t, trimestre_t = comptable.trimestre_precedent(aujourd_hui)
    fin_t = comptable.bornes(annee_t, trimestre_t)[1]
    concerne = reglages.comptable_email or Bail.objects.filter(soumis_tva=True, actif=True).exists()
    if (concerne and (aujourd_hui - fin_t).days <= 45
            and reglages.point_comptable_dernier < comptable.cle(annee_t, trimestre_t)):
        alertes.append({"type": "comptable", "message": (
            f"Point TVA du {comptable.ordinal(trimestre_t)} trimestre {annee_t} à envoyer au comptable "
            "(demander à Claude : « prépare le point TVA du trimestre »).")})
    en_attente = PieceRecue.objects.filter(statut='A_TRAITER').count()
    if en_attente:
        alertes.append({"type": "factures", "message": (
            f"{en_attente} facture(s) reçue(s) à traiter (voir lister_pieces_a_traiter).")})
    from . import sauvegardes
    probleme_sauvegarde = sauvegardes.alerte()
    if probleme_sauvegarde:
        alertes.append({"type": "sauvegarde", "message": probleme_sauvegarde})
    for immeuble in Immeuble.objects.filter(dossier_archives=''):
        alertes.append({"immeuble_id": immeuble.pk, "immeuble": immeuble.nom, "type": "archives",
                        "message": "Aucun dossier d'archives choisi : rien ne peut y être enregistré."})
    return {"date_du_jour": aujourd_hui, "nombre": len(alertes), "alertes": alertes}


# --------------------------------------------------------------------------- documents

@outil(
    "preparer_document", "Préparer un document (PDF)",
    "Calcule et fabrique un document pour un bail. Renvoie les montants, un lien de téléchargement "
    "(valable 7 jours, connexion à l'application nécessaire) et, avec archiver=true, le chemin du PDF "
    "enregistré dans le dossier d'archives du bien. Une copie est gardée dans la liste « Documents "
    "générés » du bail (onglet Documents), où la personne peut l'ouvrir, la regénérer ou la supprimer ; "
    "le même document refait remplace l'ancienne copie. conserver=false pour un simple calcul de "
    "vérification, sans copie. "
    "type=quittance ou avis_echeance : « mois » = liste de mois AAAA-MM (un PDF, une page par période ; "
    "montants au prorata en cas d'entrée, de sortie ou de révision en cours de période ; pour un bail "
    "trimestriel, donner le premier mois de chaque trimestre). "
    "type=regularisation : date_debut et date_fin ; enregistrer_regularisation=true l'ajoute aussi à "
    "l'historique du bail (à demander explicitement à la personne). "
    "type=revision_loyer : nouvel_indice, trimestre (ex. « T3 2026 ») et date_application ; produit le "
    "courrier seulement, sans créer la nouvelle tarification. Archivé dans <dossier du bien>/<année>/Locataires "
    "(année : début de la première période, fin d'une régularisation, date d'application d'une révision).",
    {
        "type": {"type": "string", "enum": list(documents.TYPES)},
        "bail_id": ENTIER,
        "mois": {"type": "array", "items": {"type": "string"}, "description": "Mois au format AAAA-MM."},
        "date_debut": DATE, "date_fin": DATE,
        "enregistrer_regularisation": BOOLEEN,
        "nouvel_indice": NOMBRE, "trimestre": TEXTE, "date_application": DATE,
        "archiver": {"type": "boolean", "description": "Enregistrer aussi le PDF dans le dossier d'archives du bien."},
        "conserver": {"type": "boolean", "description": "Garder une copie dans « Documents générés » (par défaut : oui)."},
        "type_archive": TYPE_ARCHIVE,
    },
    requis=("type", "bail_id"),
)
def preparer_document(utilisateur, type, bail_id, mois=None, date_debut=None, date_fin=None,
                      enregistrer_regularisation=False, nouvel_indice=None, trimestre=None,
                      date_application=None, archiver=False, conserver=True, type_archive=None):
    type_archive = _erreur_archives(rangement.verifier_type, type_archive) or 'locataires'
    params = {"type": type, "bail_id": bail_id}
    if type in ('quittance', 'avis_echeance'):
        params["mois"] = mois or []
    elif type == 'regularisation':
        params.update(date_debut=date_debut, date_fin=date_fin)
    elif type == 'revision_loyer':
        if nouvel_indice is None or not date_application:
            raise ErreurOutil("revision_loyer : nouvel_indice et date_application sont obligatoires.")
        params.update(nouvel_indice=str(nouvel_indice), trimestre=trimestre or '',
                      date_application=date_application)

    try:
        document = documents.produire_document(
            params, enregistrer_regularisation=bool(enregistrer_regularisation and type == 'regularisation'))
    except documents.ErreurDocument as e:
        raise ErreurOutil(str(e))

    copie = None
    if conserver:
        copie = documents.conserver(
            {**params, "enregistrer_regularisation": bool(enregistrer_regularisation and type == 'regularisation')},
            document, source='CLAUDE')

    chemin_archive = None
    if archiver:
        chemin_archive = _archiver(document['bail'].local.immeuble, document['nom_fichier'], document['pdf'],
                                   document['date_document'].year, type_archive)

    lien = _url(reverse('app_document_lien', kwargs={'jeton': documents.jeton_de_lien(params)}))
    return {
        "document": document['nom_fichier'],
        "bail_id": bail_id,
        "montants": document['resume'],
        "lien_telechargement": lien,
        "copie_dans_l_application": {"id": copie.pk, "libelle": copie.libelle} if copie else None,
        "archive": {
            "chemin": chemin_archive,
            "lien": _url(reverse('app_archives_fichier') + '?' + urlencode({'chemin': chemin_archive})),
        } if chemin_archive else None,
    }


# --------------------------------------------------------------------------- archives du NAS

@outil(
    "explorer_archives", "Parcourir les archives du NAS",
    "Liste les sous-dossiers et fichiers d'un dossier des archives (lecture seule). chemin vide = racine. "
    "Indique aussi quel dossier est choisi pour chaque immeuble. Les documents y sont rangés par année puis "
    "par type : <dossier du bien>/<AAAA>/<Type>/. Avec immeuble_id (au lieu de chemin) : part du dossier du "
    "bien, puis de l'année (annee) et du type (type_archive) s'ils sont donnés.",
    {"chemin": {"type": "string", "description": "Chemin relatif à la racine des archives, ex. « Appart A/Factures »."},
     "immeuble_id": ENTIER, "annee": ENTIER, "type_archive": TYPE_ARCHIVE},
    lecture_seule=True,
)
def explorer_archives(utilisateur, chemin='', immeuble_id=None, annee=None, type_archive=None):
    if immeuble_id is not None:
        chemin = _erreur_archives(archives.chemin_de_rangement, _immeuble(immeuble_id), annee, type_archive)
    elif annee is not None or type_archive is not None:
        raise ErreurOutil("annee et type_archive s'utilisent avec immeuble_id.")
    contenu = _erreur_archives(archives.lister, chemin)
    contenu["dossiers_choisis"] = [
        {"immeuble_id": i.pk, "immeuble": i.nom, "dossier": i.dossier_archives or None}
        for i in Immeuble.objects.order_by('nom')
    ]
    return contenu


@outil(
    "apercu_rangement_archives", "Aperçu du rangement des anciennes archives",
    "Lecture seule, rien n'est déplacé : pour chaque dossier d'archives de bien, les fichiers encore posés "
    "à plat (pas dans <année>/<type>/) et où le rangement les mettrait (ancien -> nouveau), d'après la base "
    "(pièces reçues, quittances envoyées) puis le nom du fichier ; « a_verifier » quand le type ou l'année "
    "sont devinés ; doublons signalés (identique = même contenu, probable = « nom-2 » à côté de « nom » "
    "au contenu différent), rangés eux aussi avec la mention dans leur nom. Le rangement lui-même se fait "
    "sur le NAS par la commande « python manage.py ranger_archives --apply », lancée par la personne.",
    {"immeuble_id": ENTIER, "limite": ENTIER},
    lecture_seule=True,
)
def apercu_rangement_archives(utilisateur, immeuble_id=None, limite=300):
    immeubles = [_immeuble(immeuble_id)] if immeuble_id is not None else None
    plan = _erreur_archives(rangement.planifier, immeubles)
    limite = max(1, min(int(limite or 300), 1000))
    reste = limite
    dossiers = []
    for dossier in plan['dossiers']:
        montres = dossier['deplacements'][:reste]
        reste -= len(montres)
        dossiers.append({
            "dossier": dossier['dossier'], "immeubles": dossier['immeubles'],
            "nombre_a_ranger": len(dossier['deplacements']),
            "deplacements": [{k: d[k] for k in ('ancien', 'nouveau', 'origine', 'a_verifier', 'doublon',
                                                'doublon_de', 'nom_deja_pris', 'lie_a')} for d in montres],
            "sous_dossiers_non_touches": dossier['sous_dossiers_non_touches'],
        })
    return {"dossiers": dossiers, "totaux": plan['totaux'], "erreurs": plan['erreurs'],
            "liste_tronquee": plan['totaux']['fichiers'] > limite}


@outil(
    "definir_dossier_archives", "Choisir le dossier d'archives d'un bien",
    "Fixe le seul dossier où l'application pourra enregistrer des documents pour cet immeuble (elle n'y "
    "crée que de nouveaux fichiers, sans jamais modifier ni supprimer l'existant). Le dossier doit déjà "
    "exister. chemin vide = retirer le droit d'écriture. À faire uniquement après accord explicite de la "
    "personne sur le dossier exact.",
    {"immeuble_id": ENTIER, "chemin": TEXTE}, requis=("immeuble_id", "chemin"),
)
def definir_dossier_archives(utilisateur, immeuble_id, chemin):
    immeuble = _immeuble(immeuble_id)
    ancien = immeuble.dossier_archives or None
    if chemin.strip():
        immeuble.dossier_archives = _erreur_archives(archives.verifier_dossier_ecriture, chemin)
    else:
        immeuble.dossier_archives = ''
    immeuble.save(update_fields=['dossier_archives'])
    journal.info("Dossier d'archives de %s : %r -> %r (par %s)", immeuble.pk, ancien,
                 immeuble.dossier_archives, utilisateur)
    return {
        "immeuble": {"id": immeuble.pk, "nom": immeuble.nom},
        "ancien_dossier": ancien,
        "nouveau_dossier": immeuble.dossier_archives or None,
    }


# --------------------------------------------------------------------------- factures reçues

DESTINATIONS = {
    'depense': 'DEPENSE', 'charge_fiscale': 'CHARGE_FISCALE', 'les_deux': 'LES_DEUX', 'archive': 'ARCHIVE',
}
TYPES_CHARGE_FISCALE = [code for code, _ in ChargeFiscale.TYPE_CHARGE_CHOICES]
STATUTS_PIECE = {'a_traiter': ['A_TRAITER'], 'traitee': ['TRAITEE'], 'ignoree': ['IGNOREE'],
                 'toutes': ['A_TRAITER', 'TRAITEE', 'IGNOREE']}


def _archiver(immeuble, nom_fichier, contenu, annee, type_archive):
    """Copie dans <dossier du bien>/<année du document>/<Type>/ ; renvoie le chemin relatif."""
    return _erreur_archives(archives.enregistrer_nouveau_fichier, immeuble, nom_fichier, contenu,
                            annee=annee, type_archive=type_archive)


def _piece(piece_id):
    piece = PieceRecue.objects.filter(pk=piece_id).first()
    if not piece:
        raise ErreurOutil(f"Pièce n° {piece_id} introuvable (voir lister_pieces_a_traiter).")
    return piece


def _piece_resume(piece):
    resume = {
        "id": piece.pk,
        "nom": piece.nom_origine,
        "format": "pdf" if piece.est_pdf else "csv" if piece.est_texte else "image",
        "taille_ko": max(1, piece.taille // 1024),
        "recue_le": timezone.localtime(piece.recue_le).strftime('%Y-%m-%d %H:%M'),
        "note": piece.note or None,
        "statut": piece.get_statut_display(),
        "lien": _url(piece.fichier.url),
    }
    if piece.statut != 'A_TRAITER':
        resume.update(traitee_le=timezone.localtime(piece.traitee_le).strftime('%Y-%m-%d %H:%M')
                      if piece.traitee_le else None, resultat=piece.resultat or None)
    return resume


def _fournisseur_resume(f):
    return {
        "id": f.pk, "nom": f.nom, "reference": f.reference or None,
        "immeuble_id": f.immeuble_id, "immeuble": f.immeuble.nom if f.immeuble else None,
        "destination": f.destination.lower(),
        "cle_repartition_id": f.cle_repartition_id,
        "cle_repartition": f.cle_repartition.nom if f.cle_repartition else None,
        "type_charge_fiscale": f.type_charge_fiscale or None,
        "type_archive": f.type_archive or None,
        "libelle_habituel": f.libelle or None, "payee_compte_perso_habituellement": f.payee_compte_perso,
        "notes": f.notes or None,
        "nombre_factures": f.nombre_factures, "derniere_facture": f.derniere_facture,
    }


def _date_iso(valeur, champ):
    try:
        return datetime.date.fromisoformat(str(valeur))
    except ValueError:
        raise ErreurOutil(f"{champ} : date invalide {valeur!r} (format AAAA-MM-JJ).")


def _euros(montant):
    """123.45 -> « 123,45 € » (pour les textes lus par la personne)."""
    return f"{montant:.2f} €".replace('.', ',')


def _montant(valeur, champ):
    montant = Decimal(str(valeur)).quantize(Decimal('0.01'))
    if montant <= 0:
        raise ErreurOutil(f"{champ} : le montant doit être positif.")
    return montant


def _cle(cle_repartition_id, immeuble):
    cle = CleRepartition.objects.filter(pk=cle_repartition_id, immeuble=immeuble).first()
    if not cle:
        raise ErreurOutil(f"Clé de répartition n° {cle_repartition_id} introuvable pour « {immeuble.nom} ».")
    return cle


def _valider(objet):
    try:
        objet.full_clean()
    except ValidationError as e:
        raise ErreurOutil(" ".join(f"{champ} : {' '.join(msgs)}" for champ, msgs in e.message_dict.items()))


@outil(
    "lister_pieces_a_traiter", "Factures et relevés reçus à traiter",
    "Pièces (photos, PDF, relevés bancaires en CSV) envoyées par la personne depuis la page Factures de "
    "l'application, avec tout ce qu'il faut pour les classer : la mémoire des fournisseurs (comment leurs "
    "factures ont été classées jusqu'ici), les immeubles (dossier d'archives, clés de répartition) et les "
    "types de charges fiscales. Ensuite, pour chaque pièce : lire_piece pour la regarder, puis "
    "classer_facture pour une facture ; pour un appel de fonds ou un décompte annuel de syndic de "
    "copropriété (fournisseur de destination « copropriete », bien en_copropriete), "
    "classer_releve_copropriete ; pour un relevé bancaire, operations_attendues puis "
    "classer_document. Fournisseur connu et facture semblable aux précédentes : classer comme d'habitude "
    "en l'annonçant. Sinon (nouveau fournisseur, bien ou montant incertain) : proposer le classement et "
    "attendre l'accord. statut=traitee ou ignoree pour retrouver ce qui a déjà été fait.",
    {"statut": {"type": "string", "enum": list(STATUTS_PIECE)}},
    lecture_seule=True,
)
def lister_pieces_a_traiter(utilisateur, statut='a_traiter'):
    if statut not in STATUTS_PIECE:
        raise ErreurOutil(f"statut : valeurs possibles {', '.join(STATUTS_PIECE)}.")
    choisies = PieceRecue.objects.filter(statut__in=STATUTS_PIECE[statut])
    ordre = 'recue_le' if statut == 'a_traiter' else '-traitee_le'
    pieces_liste = list(choisies.order_by(ordre)[:50])
    en_copropriete = set(ReleveCopropriete.objects.values_list('immeuble_id', flat=True))
    return {
        "statut": statut,
        "nombre": choisies.count(),
        "pieces": [_piece_resume(p) for p in pieces_liste],
        "fournisseurs_connus": [
            _fournisseur_resume(f)
            for f in Fournisseur.objects.select_related('immeuble', 'cle_repartition')
        ],
        "immeubles": [
            {"id": i.pk, "nom": i.nom, "ville": i.ville, "dossier_archives": i.dossier_archives or None,
             "en_copropriete": i.pk in en_copropriete,
             "cles_repartition": [{"id": c.pk, "nom": c.nom} for c in i.cles_repartition.all()]}
            for i in Immeuble.objects.prefetch_related('cles_repartition').order_by('nom')
        ],
        "types_charge_fiscale": dict(ChargeFiscale.TYPE_CHARGE_CHOICES),
        "page_envoi": _url(reverse('app_factures')),
    }


@outil(
    "lire_piece", "Regarder une facture reçue",
    "Montre la pièce : l'image de la photo ; pour un PDF, le texte extrait et l'image des pages "
    "(3 pages à la fois ; « page » pour la suite ; avec_images=false pour le texte seul, suffisant pour "
    "un relevé bancaire) ; pour un CSV, son texte. Facture : lire le fournisseur, la date, le montant TTC, "
    "la période couverte et un éventuel n° de client ou de contrat (utile pour reconnaître le bien).",
    {"piece_id": ENTIER, "page": ENTIER, "avec_images": BOOLEEN}, requis=("piece_id",), lecture_seule=True,
)
def lire_piece(utilisateur, piece_id, page=1, avec_images=True):
    piece = _piece(piece_id)
    try:
        lecture = pieces.images_pour_claude(piece, page, avec_images=avec_images)
    except pieces.ErreurPiece as e:
        raise ErreurOutil(str(e))
    except FileNotFoundError:
        raise ErreurOutil("Le fichier de cette pièce est introuvable sur le disque.")
    donnees = {
        "piece": _piece_resume(piece),
        "pages_total": lecture['pages_total'],
        "pages_montrees": lecture['pages_montrees'],
    }
    if lecture['texte'] is not None:
        donnees["texte_csv" if piece.est_texte else "texte_pdf"] = lecture['texte']
    return AvecImages(donnees, lecture['images'])


@outil(
    "classer_facture", "Enregistrer et archiver une facture reçue",
    "Classe une pièce à traiter (pas un appel ou un décompte de syndic de copropriété : "
    "classer_releve_copropriete). destination : depense = charge à répartir entre les locataires "
    "(cle_repartition_id obligatoire, comptée dans les régularisations de charges ; date_debut et "
    "date_fin = période couverte par la facture) ; charge_fiscale = charge déductible non récupérable "
    "(type_charge_fiscale obligatoire) ; les_deux = les deux (montant_a_repartir et montant_deductible "
    "si la facture se partage, ex. taxe foncière et taxe d'ordures ménagères) ; archive = seulement "
    "archiver. La pièce devient le justificatif. Avec archiver (par défaut), une copie est enregistrée "
    "dans le dossier d'archives du bien, sous <année de la facture>/<type>/, nommée « date fournisseur - "
    "libellé - montant » ; type_archive (facultatif) force le dossier, sinon il vient de la mémoire du "
    "fournisseur, puis du type de charge et du nom (EDF -> Énergie...), et il est retenu. Le fournisseur "
    "est retenu pour la prochaine fois (reference_fournisseur = n° de client ou de contrat, "
    "notes_fournisseur = ce qui aidera à classer ses prochaines factures). payee_compte_perso=true si "
    "la facture a été payée depuis le compte personnel et non le compte de la gestion (signalé au "
    "comptable ; en cas de doute et sans habitude connue du fournisseur, le demander). Refuse une "
    "dépense ou charge identique déjà enregistrée, sauf confirmer_doublon=true (après accord de la "
    "personne). Pour un bail soumis à la TVA, donner montant_tva (TVA de la facture) et est_une_taxe=true "
    "pour une taxe (taxe foncière, ordures ménagères) : la régularisation part du hors taxe. "
    "Facture d'eau : destination depense, clé de l'eau (mode consommation), date_debut et "
    "date_fin = période de consommation facturée, volume_m3 = m³ du compteur général sur cette période "
    "(différence d'index), montant = total TTC abonnement compris : le prix réel du m³ en est déduit "
    "(voir lire_eau).",
    {
        "piece_id": ENTIER, "immeuble_id": ENTIER,
        "fournisseur": {"type": "string", "description": "Nom court du fournisseur, ex. « EDF »."},
        "date": {"type": "string", "description": "Date de la facture, AAAA-MM-JJ."},
        "montant": {"type": "number", "description": "Montant TTC total de la facture, en euros."},
        "libelle": {"type": "string", "description": "Libellé de la dépense, tel qu'il apparaîtra "
                                                     "(ex. « EDF - Électricité parties communes »)."},
        "destination": {"type": "string", "enum": list(DESTINATIONS)},
        "cle_repartition_id": ENTIER,
        "montant_a_repartir": NOMBRE,
        "date_debut": DATE, "date_fin": DATE,
        "volume_m3": {"type": "number", "description": "Facture d'eau : m³ du compteur général sur la période."},
        "montant_tva": {"type": "number", "description": "Dépense : TVA de la part à répartir, lue sur la facture "
                                                         "(0 si aucune). Sert aux baux soumis à la TVA."},
        "est_une_taxe": {"type": "boolean", "description": "Dépense : c'est une taxe (taxe foncière, ordures "
                                                           "ménagères) ; refacturée sans TVA aux baux soumis à la TVA."},
        "type_charge_fiscale": {"type": "string", "enum": TYPES_CHARGE_FISCALE},
        "montant_deductible": NOMBRE,
        "annee_fiscale": ENTIER,
        "reference_fournisseur": TEXTE,
        "notes_fournisseur": TEXTE,
        "payee_compte_perso": BOOLEEN,
        "archiver": BOOLEEN,
        "type_archive": TYPE_ARCHIVE,
        "confirmer_doublon": BOOLEEN,
    },
    requis=("piece_id", "immeuble_id", "fournisseur", "date", "montant", "libelle", "destination"),
)
def classer_facture(utilisateur, piece_id, immeuble_id, fournisseur, date, montant, libelle, destination,
                    cle_repartition_id=None, montant_a_repartir=None, date_debut=None, date_fin=None,
                    type_charge_fiscale=None, montant_deductible=None, annee_fiscale=None,
                    reference_fournisseur='', notes_fournisseur=None, payee_compte_perso=False, archiver=True,
                    confirmer_doublon=False, volume_m3=None, montant_tva=None, est_une_taxe=False,
                    type_archive=None):
    piece = _piece(piece_id)
    if piece.statut != 'A_TRAITER':
        raise ErreurOutil(f"Cette pièce est déjà « {piece.get_statut_display()} » : {piece.resultat}")
    immeuble = _immeuble(immeuble_id)
    if destination not in DESTINATIONS:
        raise ErreurOutil(f"destination : valeurs possibles {', '.join(DESTINATIONS)}.")
    code = DESTINATIONS[destination]
    nom_fournisseur = (fournisseur or '').strip()[:200]
    libelle = (libelle or '').strip()[:200]
    if not nom_fournisseur or not libelle:
        raise ErreurOutil("fournisseur et libelle ne peuvent pas être vides.")
    date_facture = _date_iso(date, "date")
    total = _montant(montant, "montant")
    reference = (reference_fournisseur or '').strip()[:100]
    if code == 'ARCHIVE' and not archiver:
        raise ErreurOutil("destination=archive avec archiver=false : il n'y aurait rien à faire.")
    type_choisi = _erreur_archives(rangement.verifier_type, type_archive)
    type_archive = rangement.type_pour_facture(
        type_choisi, _memoire_du_fournisseur(nom_fournisseur, immeuble, reference), volume_m3,
        type_charge_fiscale or '', nom_fournisseur, libelle)

    a_repartir = deductible = None
    cle = None
    if code in ('DEPENSE', 'LES_DEUX'):
        if not cle_repartition_id:
            noms = ", ".join(f"{c.pk} = {c.nom}" for c in immeuble.cles_repartition.all())
            raise ErreurOutil(
                "cle_repartition_id est obligatoire pour une charge à répartir (sans clé, elle ne serait "
                f"comptée dans aucune régularisation). Clés de « {immeuble.nom} » : {noms or 'aucune'}.")
        cle = _cle(cle_repartition_id, immeuble)
        a_repartir = _montant(montant_a_repartir if montant_a_repartir is not None else total, "montant_a_repartir")
    if code in ('CHARGE_FISCALE', 'LES_DEUX'):
        if type_charge_fiscale not in TYPES_CHARGE_FISCALE:
            raise ErreurOutil(f"type_charge_fiscale obligatoire : {', '.join(TYPES_CHARGE_FISCALE)}.")
        deductible = _montant(montant_deductible if montant_deductible is not None else total,
                              "montant_deductible")
    annee = annee_fiscale or date_facture.year
    if not 1990 <= annee <= 2100:
        raise ErreurOutil("annee_fiscale : valeur invalide.")

    if not confirmer_doublon:
        doublons = []
        if a_repartir is not None:
            doublons += [f"dépense n° {d.pk} « {d.libelle} » du {d.date:%d/%m/%Y}"
                         for d in immeuble.depenses.filter(date=date_facture, montant=a_repartir)]
        if deductible is not None:
            doublons += [f"charge fiscale n° {c.pk} {c.get_type_charge_display()} {c.annee}"
                         for c in immeuble.charges_fiscales.filter(annee=annee, type_charge=type_charge_fiscale,
                                                                   montant=deductible)]
        if doublons:
            raise ErreurOutil(
                "Doublon possible, rien n'a été enregistré : " + " ; ".join(doublons) + ". S'il s'agit bien "
                "d'une autre facture, recommencer avec confirmer_doublon=true après accord de la personne.")

    resultat = []
    depense = charge = None
    if a_repartir is not None:
        depense = Depense(immeuble=immeuble, cle_repartition=cle, date=date_facture, libelle=libelle,
                          montant=a_repartir,
                          date_debut=_date_iso(date_debut, "date_debut") if date_debut else None,
                          date_fin=_date_iso(date_fin, "date_fin") if date_fin else None,
                          volume_m3=_montant(volume_m3, "volume_m3") if volume_m3 is not None else None,
                          montant_tva=_montant(montant_tva, "montant_tva") if montant_tva is not None else None,
                          est_une_taxe=bool(est_une_taxe),
                          payee_compte_perso=payee_compte_perso)
        depense.justificatif.name = piece.fichier.name
        _valider(depense)
        depense.save()
        resultat.append(f"dépense n° {depense.pk} ({_euros(a_repartir)}, clé {cle.nom})")
    if deductible is not None:
        charge = ChargeFiscale(immeuble=immeuble, type_charge=type_charge_fiscale, annee=annee, date_facture=date_facture,
                               montant=deductible, libelle=libelle, payee_compte_perso=payee_compte_perso)
        charge.justificatif.name = piece.fichier.name
        _valider(charge)
        charge.save()
        resultat.append(f"charge fiscale n° {charge.pk} ({charge.get_type_charge_display()} {annee}, "
                        f"{_euros(deductible)})")

    # L'archivage vient en dernier : s'il est impossible (pas de dossier choisi),
    # l'erreur annule tout ce qui précède (transaction de appeler()).
    chemin_archive = ''
    if archiver:
        chemin_archive = _archiver(immeuble, pieces.nom_archive(piece, date_facture, nom_fournisseur, libelle, total),
                                   pieces.lire_contenu(piece), date_facture.year, type_archive)
        resultat.append(f"archivée dans « {chemin_archive} »")

    # Le dossier n'est retenu que s'il a été choisi ou reconnu (pas le repli « Divers »).
    memoire = _retenir_fournisseur(nom_fournisseur, immeuble, reference, code, cle, type_charge_fiscale or '',
                                   libelle, notes_fournisseur, date_facture, payee_compte_perso,
                                   type_archive=type_archive if type_choisi or type_archive != 'divers' else None)
    if payee_compte_perso:
        resultat.append("payée par le compte perso")

    piece.statut = 'TRAITEE'
    piece.traitee_le = timezone.now()
    piece.immeuble = immeuble
    piece.fournisseur = memoire
    piece.depense = depense
    piece.charge_fiscale = charge
    piece.chemin_archive = chemin_archive
    piece.date_document = date_facture
    piece.montant = total
    piece.payee_compte_perso = payee_compte_perso
    piece.resultat = f"{nom_fournisseur}, {date_facture:%d/%m/%Y}, {_euros(total)} → " + " ; ".join(resultat)
    piece.save()
    journal.info("Facture classée par %s : pièce %s → %s", utilisateur, piece.pk, piece.resultat)
    return {
        "piece_id": piece.pk,
        "resultat": piece.resultat,
        "depense_id": depense.pk if depense else None,
        "charge_fiscale_id": charge.pk if charge else None,
        "archive": {
            "chemin": chemin_archive,
            "lien": _url(reverse('app_archives_fichier') + '?' + urlencode({'chemin': chemin_archive})),
        } if chemin_archive else None,
        "fournisseur_memorise": _fournisseur_resume(memoire),
        "reste_a_traiter": PieceRecue.objects.filter(statut='A_TRAITER').count(),
    }


def _memoire_du_fournisseur(nom, immeuble, reference):
    """Ligne de mémoire existante du fournisseur pour ce bien (ou None)."""
    du_bien = Fournisseur.objects.filter(nom__iexact=nom, immeuble=immeuble)
    memoire = du_bien.filter(reference__iexact=reference).first()
    if memoire is None and not reference and du_bien.count() == 1:
        memoire = du_bien.first()
    if memoire is None and reference:
        memoire = du_bien.filter(reference='').first()
    return memoire


def _retenir_fournisseur(nom, immeuble, reference, destination, cle, type_charge, libelle, notes, date_facture,
                         payee_compte_perso=False, type_archive=None):
    """Met à jour (ou crée) la ligne de mémoire du fournisseur pour ce bien."""
    memoire = _memoire_du_fournisseur(nom, immeuble, reference)
    if memoire is None:
        memoire = Fournisseur(nom=nom, immeuble=immeuble)
    if type_archive:
        memoire.type_archive = type_archive
    if reference:
        memoire.reference = reference
    memoire.destination = destination
    memoire.cle_repartition = cle
    memoire.type_charge_fiscale = type_charge
    memoire.libelle = libelle
    memoire.payee_compte_perso = payee_compte_perso
    if notes is not None:
        memoire.notes = notes.strip()
    memoire.nombre_factures += 1
    if not memoire.derniere_facture or date_facture > memoire.derniere_facture:
        memoire.derniere_facture = date_facture
    memoire.save()
    return memoire


@outil(
    "ignorer_piece", "Mettre de côté une pièce reçue",
    "Marque une pièce comme ignorée, sans rien enregistrer ni archiver (envoi en double, document "
    "sans rapport...), avec la raison. La personne peut la remettre à traiter depuis la page Factures.",
    {"piece_id": ENTIER, "raison": TEXTE}, requis=("piece_id", "raison"),
)
def ignorer_piece(utilisateur, piece_id, raison):
    piece = _piece(piece_id)
    if piece.statut != 'A_TRAITER':
        raise ErreurOutil(f"Cette pièce est déjà « {piece.get_statut_display()} ».")
    piece.statut = 'IGNOREE'
    piece.traitee_le = timezone.now()
    piece.resultat = f"Ignorée : {raison.strip()[:500]}"
    piece.save(update_fields=['statut', 'traitee_le', 'resultat'])
    return {"piece_id": piece.pk, "resultat": piece.resultat,
            "reste_a_traiter": PieceRecue.objects.filter(statut='A_TRAITER').count()}


@outil(
    "memoriser_fournisseur", "Corriger la mémoire d'un fournisseur",
    "Crée, corrige ou supprime (supprimer=true) une ligne de la mémoire des fournisseurs, par exemple "
    "quand la personne précise à quel bien correspond un n° de contrat. Avec fournisseur_id : modifie "
    "cette ligne (seuls les paramètres donnés changent) ; sans : crée une ligne (nom obligatoire). "
    "classer_facture tient déjà la mémoire à jour : cet outil sert aux corrections.",
    {
        "fournisseur_id": ENTIER, "nom": TEXTE, "immeuble_id": ENTIER, "reference": TEXTE,
        "destination": {"type": "string", "enum": list(DESTINATIONS)},
        "cle_repartition_id": ENTIER,
        "type_charge_fiscale": {"type": "string", "enum": TYPES_CHARGE_FISCALE},
        "type_archive": {**TYPE_ARCHIVE, "description": "Dossier de rangement de ses factures dans les archives "
                                                        "(sous l'année) : " + ", ".join(archives.TYPES_ARCHIVE)},
        "libelle": TEXTE, "notes": TEXTE, "payee_compte_perso": BOOLEEN, "supprimer": BOOLEEN,
    },
)
def memoriser_fournisseur(utilisateur, fournisseur_id=None, nom=None, immeuble_id=None, reference=None,
                          destination=None, cle_repartition_id=None, type_charge_fiscale=None, libelle=None,
                          notes=None, payee_compte_perso=None, supprimer=False, type_archive=None):
    if fournisseur_id:
        memoire = Fournisseur.objects.filter(pk=fournisseur_id).first()
        if not memoire:
            raise ErreurOutil(f"Fournisseur n° {fournisseur_id} introuvable (voir lister_pieces_a_traiter).")
        if supprimer:
            resume = _fournisseur_resume(memoire)
            memoire.delete()
            return {"supprime": resume}
    else:
        if supprimer:
            raise ErreurOutil("supprimer=true demande fournisseur_id.")
        if not (nom or '').strip():
            raise ErreurOutil("nom est obligatoire pour créer une ligne.")
        memoire = Fournisseur()
    if nom is not None and nom.strip():
        memoire.nom = nom.strip()[:200]
    if immeuble_id is not None:
        memoire.immeuble = _immeuble(immeuble_id)
    if reference is not None:
        memoire.reference = reference.strip()[:100]
    if destination is not None:
        if destination not in DESTINATIONS:
            raise ErreurOutil(f"destination : valeurs possibles {', '.join(DESTINATIONS)}.")
        memoire.destination = DESTINATIONS[destination]
    if cle_repartition_id is not None:
        if not memoire.immeuble:
            raise ErreurOutil("Une clé de répartition demande un immeuble (immeuble_id).")
        memoire.cle_repartition = _cle(cle_repartition_id, memoire.immeuble)
    elif memoire.cle_repartition and memoire.cle_repartition.immeuble_id != memoire.immeuble_id:
        memoire.cle_repartition = None
    if type_charge_fiscale is not None:
        memoire.type_charge_fiscale = type_charge_fiscale
    if type_archive is not None:
        memoire.type_archive = _erreur_archives(rangement.verifier_type, type_archive) or ''
    if libelle is not None:
        memoire.libelle = libelle.strip()[:200]
    if notes is not None:
        memoire.notes = notes.strip()
    if payee_compte_perso is not None:
        memoire.payee_compte_perso = payee_compte_perso
    _valider(memoire)
    memoire.save()
    return {"fournisseur": _fournisseur_resume(memoire)}



# --------------------------------------------------------------------------- relevé bancaire

def _periodes_de_loyer(bail, debut, fin):
    """Débuts des périodes de paiement du bail (mois ou trimestres comptés depuis
    son entrée) qui touchent l'intervalle [debut, fin]."""
    from dateutil.relativedelta import relativedelta

    pas = relativedelta(months=3 if bail.frequence_paiement == 'TRIMESTRIEL' else 1)
    periode = datetime.date(bail.date_debut.year, bail.date_debut.month, 1)
    while periode <= fin:
        if BailCalculator.fin_periode_paiement(bail, periode) >= debut:
            yield periode
        periode += pas


@outil(
    "operations_attendues", "Ce qui devrait figurer sur le relevé bancaire",
    "Pour vérifier un relevé bancaire (lire_piece) sur la période date_debut → date_fin (un an au plus). "
    "Crédits attendus : une échéance par période de loyer qui touche l'intervalle (montant charges "
    "comprises, au prorata en cas d'entrée, de sortie ou de révision), avec les noms des locataires pour "
    "reconnaître les virements ; régularisations de charges non marquées payées (solde positif = dû par "
    "le locataire, négatif = à lui rendre). Débits attendus : échéances de crédit et dépenses "
    "enregistrées (celles payées par le compte perso n'apparaissent pas sur le relevé de la gestion). "
    "Un loyer peut arriver en plusieurs virements (part CAF/APL + locataire) ou juste "
    "avant/après la période (relevé voisin). Comparer et dire clairement : reçu, manquant, écart de "
    "montant, opérations du relevé qui ne correspondent à rien. Ne modifie rien.",
    {"date_debut": DATE, "date_fin": DATE}, requis=("date_debut", "date_fin"), lecture_seule=True,
)
def operations_attendues(utilisateur, date_debut, date_fin):
    from .exceptions import InvalidPeriodError, TarificationNotFoundError

    debut, fin = _date_iso(date_debut, "date_debut"), _date_iso(date_fin, "date_fin")
    if fin < debut:
        raise ErreurOutil("date_fin doit suivre date_debut.")
    if (fin - debut).days > 400:
        raise ErreurOutil("Période trop longue : un an au plus.")

    loyers = []
    baux = Bail.objects.select_related('local__immeuble').prefetch_related('occupants', 'tarifications')
    for bail in baux.order_by('local__immeuble__nom', 'local__numero_porte'):
        termine = bail.date_fin is not None and bail.date_fin < debut
        if bail.date_debut > fin or termine or not (bail.actif or bail.date_fin):
            continue
        reference = {"bail_id": bail.pk, "immeuble": bail.local.immeuble.nom, "porte": bail.local.numero_porte,
                     "locataires": _personnes(bail)}
        for periode in _periodes_de_loyer(bail, debut, fin):
            try:
                montants = BailCalculator.calculer_montants_periode(bail, periode)
            except InvalidPeriodError:
                continue
            except TarificationNotFoundError as e:
                loyers.append({**reference, "periode_du": periode, "erreur": str(e)})
                continue
            loyers.append({
                **reference, "periode_du": montants['debut'], "periode_au": montants['fin'],
                "frequence": bail.get_frequence_paiement_display().lower(),
                "montant_attendu": montants['total'], "loyer_hc": montants['loyer_hc'],
                "charges": montants['charges'] + montants['taxes'], "tva": montants['montant_tva'],
                "prorata": montants['est_prorata'],
            })

    regularisations = [
        {"bail_id": r.bail_id, "immeuble": r.bail.local.immeuble.nom, "porte": r.bail.local.numero_porte,
         "locataires": _personnes(r.bail), "periode": [r.date_debut, r.date_fin], "solde": r.solde}
        for r in Regularisation.objects.select_related('bail__local__immeuble').prefetch_related(
            'bail__occupants').filter(payee=False)
    ]
    echeances = [
        {"immeuble": e.credit.immeuble.nom, "banque": e.credit.nom_banque, "numero_pret": e.credit.numero_pret or None,
         "date": e.date_echeance, "montant": e.mensualite_totale, "marquee_payee": e.payee}
        for e in EcheanceCredit.objects.select_related('credit__immeuble').filter(
            date_echeance__range=(debut, fin)).order_by('date_echeance')
    ]
    depenses = [
        {"id": d.pk, "immeuble": d.immeuble.nom, "date": d.date, "libelle": d.libelle, "montant": d.montant,
         "payee_compte_perso": d.payee_compte_perso}
        for d in Depense.objects.select_related('immeuble').filter(date__range=(debut, fin)).order_by('date')
    ]
    return {
        "periode": [debut, fin],
        "credits_attendus": {
            "loyers": loyers,
            "total_loyers": sum((l["montant_attendu"] for l in loyers if "montant_attendu" in l), Decimal('0')),
            "regularisations_non_payees": regularisations,
        },
        "debits_attendus": {"echeances_credit": echeances, "depenses_enregistrees": depenses},
    }


@outil(
    "classer_document", "Classer un document reçu (relevé, courrier...)",
    "Pour une pièce qui n'est pas une facture à enregistrer (relevé bancaire vérifié, courrier, avis, "
    "contrat...) : la marque comme traitée avec un résumé de ce qui a été fait ou constaté (ex. « Relevé "
    "de novembre vérifié : 5 loyers reçus, manque A2 (650 €) »). Avec immeuble_id, en range aussi une "
    "copie dans le dossier d'archives de ce bien, sous nom_fichier (sans extension, ex. « 2026-11 Relevé "
    "Banque Populaire » ; par défaut date du jour + nom d'origine). date_document : date du document, ou "
    "dernier jour d'un relevé (le range dans le bon trimestre pour le point comptable, et sous la bonne année "
    "dans les archives). Rangée dans <dossier du bien>/<année>/<type>/ : type_archive conseillé (banque "
    "pour un relevé bancaire, impots pour un avis de taxe...), sinon déduit du nom (relevé -> Banque). "
    "Un relevé bancaire va avec l'année qu'il couvre (celui de décembre, daté de janvier, avec décembre).",
    {"piece_id": ENTIER, "resume": TEXTE, "immeuble_id": ENTIER, "nom_fichier": TEXTE, "date_document": DATE,
     "type_archive": TYPE_ARCHIVE},
    requis=("piece_id", "resume"),
)
def classer_document(utilisateur, piece_id, resume, immeuble_id=None, nom_fichier=None, date_document=None,
                     type_archive=None):
    piece = _piece(piece_id)
    if piece.statut != 'A_TRAITER':
        raise ErreurOutil(f"Cette pièce est déjà « {piece.get_statut_display()} » : {piece.resultat}")
    resume = (resume or '').strip()[:1000]
    if not resume:
        raise ErreurOutil("resume ne peut pas être vide.")
    resultat = resume
    if date_document:
        piece.date_document = _date_iso(date_document, "date_document")
    if immeuble_id:
        immeuble = _immeuble(immeuble_id)
        extension = os.path.splitext(piece.fichier.name)[1]
        base = (nom_fichier or '').strip() or \
            f"{timezone.localdate():%Y-%m-%d} {os.path.splitext(piece.nom_origine)[0]}"
        if base.lower().endswith(extension.lower()):
            base = base[:-len(extension)]
        dossier = _erreur_archives(rangement.type_pour_document, type_archive, base, piece.nom_origine, resume,
                                   piece.est_texte)
        # Année : date du document, sinon celle qui commence le nom (« 2026-11 Relevé... »), sinon l'année en cours.
        # Un relevé bancaire daté début janvier (relevé de décembre) va avec l'année qu'il couvre.
        date_complete = piece.date_document or rangement.date_en_tete(base)
        if dossier == 'banque' and date_complete and (piece.est_texte or rangement.est_un_releve(
                base, piece.nom_origine, resume)):
            annee = rangement.annee_d_un_releve(date_complete)
        else:
            annee = piece.date_document.year if piece.date_document else (
                rangement.annee_en_tete(base) or timezone.localdate().year)
        piece.chemin_archive = _archiver(immeuble, base + extension, pieces.lire_contenu(piece), annee, dossier)
        piece.immeuble = immeuble
        resultat += f" — archivé dans « {piece.chemin_archive} »"
    piece.statut = 'TRAITEE'
    piece.traitee_le = timezone.now()
    piece.resultat = resultat
    piece.save()
    return {
        "piece_id": piece.pk, "resultat": resultat,
        "archive": {
            "chemin": piece.chemin_archive,
            "lien": _url(reverse('app_archives_fichier') + '?' + urlencode({'chemin': piece.chemin_archive})),
        } if piece.chemin_archive else None,
        "reste_a_traiter": PieceRecue.objects.filter(statut='A_TRAITER').count(),
    }



# --------------------------------------------------------------------------- copropriété

def _releve_resume(releve, estime=False):
    return {
        "id": releve.pk, "nature": releve.get_nature_display(), "description": releve.description,
        "date": releve.date, "date_debut": releve.date_debut, "date_fin": releve.date_fin,
        "montant": releve.montant, "part_locative": releve.part_locative, "part_locative_estimee": estime,
        "fonds_travaux": releve.fonds_travaux, "non_recuperable": releve.non_locatif,
        "locatif_reel_exercice": releve.locatif_reel_exercice,
        "cle_repartition": releve.cle_repartition.nom if releve.cle_repartition else None,
        "justificatif": bool(releve.justificatif),
        "depense_id": releve.depense_id, "charge_fiscale_id": releve.charge_id,
        "charge_fonds_travaux_id": releve.charge_fonds_id,
    }


@outil(
    "lire_copropriete", "Copropriété : relevés du syndic et aide à la déclaration 2044",
    "Pour un bien en copropriété et une année : les relevés du syndic (appels de provisions, appels de "
    "travaux, solde d'exercice) avec leur découpage (part locative répartie sur le locataire, fonds de "
    "travaux, part non récupérable), les totaux de l'exercice, et l'aide à la déclaration n° 2044 des "
    "revenus de cette année (ligne 229 : provisions payées au syndic dans l'année, hors fonds de travaux ; "
    "ligne 230 : régularisation des provisions déduites l'année précédente = charges récupérables réelles "
    "+ excédent remboursé ; fonds de travaux à part). Aide au calcul : à vérifier avec la notice.",
    {"immeuble_id": ENTIER, "annee": ENTIER}, requis=("immeuble_id",), lecture_seule=True,
)
def lire_copropriete(utilisateur, immeuble_id, annee=None):
    from . import copropriete

    immeuble = _immeuble(immeuble_id)
    annee = annee or timezone.localdate().year
    if not 1990 <= annee <= 2100:
        raise ErreurOutil("annee : valeur invalide.")
    resume = copropriete.resume(immeuble, annee)
    aide = copropriete.aide_2044(immeuble, annee)
    return {
        "immeuble": {"id": immeuble.pk, "nom": immeuble.nom,
                     "suivi_par_le_comptable": immeuble.proprietaire.suivi_comptable},
        "annee": annee,
        "releves": [_releve_resume(l['releve'], l['estime']) for l in resume['lignes']],
        "exercice": resume['exercice'],
        "declaration_2044": {
            "ligne_229_provisions_payees": aide['ligne_229'],
            "ligne_230_regularisation": aide['ligne_230'],
            "detail_230": [{"solde": d['solde'].description, "charges_recuperables_reelles": d['locatif_reel'],
                            "excedent_rembourse": d['excedent'], "montant": d['montant'],
                            "part_locative_estimee": d['estime']} for d in aide['detail_230']],
            "fonds_travaux_verse": aide['fonds_travaux'],
            "a_verifier": "Aide au calcul d'après la notice 2044 : à vérifier avec la notice de l'année. "
                          "Le fonds de travaux n'est en principe déductible que lorsqu'il est utilisé.",
        },
    }


NATURES_COPRO = {'provision': 'PROVISION', 'travaux': 'TRAVAUX', 'solde': 'SOLDE'}


@outil(
    "classer_releve_copropriete", "Enregistrer un appel ou un solde du syndic de copropriété",
    "Enregistre une ou plusieurs lignes du compte du syndic d'un bien en copropriété (souvent lues sur "
    "une pièce reçue : appel de fonds trimestriel, décompte annuel). Chaque ligne est découpée "
    "automatiquement : part_locative -> dépense à répartir sur le locataire (régularisation de ses "
    "charges), fonds_travaux -> suivi à part (non déduit), le reste -> charge de copropriété non "
    "récupérable. nature : provision (appel de provisions courantes), travaux (appel de travaux ou "
    "exceptionnel), solde (régularisation annuelle : montant négatif s'il est en faveur du propriétaire ; "
    "locatif_reel_exercice = total de la colonne locative / « charges locatives » du décompte annuel, sa "
    "part locative est calculée). date_debut/date_fin : trimestre appelé, ou exercice entier pour un "
    "solde. Montants tels qu'écrits par le syndic : montant = total de la ligne fonds de travaux compris. "
    "Avec piece_id : la pièce sert de justificatif à toutes les lignes, est archivée (archiver, dans "
    "<dossier du bien>/<année de la 1re ligne>/Copropriété, sauf type_archive) et marquée traitée. Proposer "
    "le découpage et attendre l'accord pour un nouveau bien.",
    {
        "immeuble_id": ENTIER,
        "lignes": {"type": "array", "items": {"type": "object", "properties": {
            "nature": {"type": "string", "enum": list(NATURES_COPRO)},
            "date": DATE, "date_debut": DATE, "date_fin": DATE,
            "montant": NOMBRE, "part_locative": NOMBRE, "fonds_travaux": NOMBRE,
            "locatif_reel_exercice": NOMBRE, "libelle": TEXTE,
        }, "required": ["nature", "date", "date_debut", "date_fin", "montant"]}},
        "piece_id": ENTIER,
        "cle_repartition_id": ENTIER,
        "syndic": {"type": "string", "description": "Nom court du syndic, retenu dans la mémoire des fournisseurs."},
        "archiver": BOOLEEN,
        "type_archive": TYPE_ARCHIVE,
    },
    requis=("immeuble_id", "lignes"),
)
def classer_releve_copropriete(utilisateur, immeuble_id, lignes, piece_id=None, cle_repartition_id=None,
                               syndic=None, archiver=True, type_archive=None):
    immeuble = _immeuble(immeuble_id)
    type_archive = _erreur_archives(rangement.verifier_type, type_archive) or 'copropriete'
    if not lignes:
        raise ErreurOutil("lignes : au moins une ligne.")
    piece = None
    if piece_id is not None:
        piece = _piece(piece_id)
        if piece.statut != 'A_TRAITER':
            raise ErreurOutil(f"Cette pièce est déjà « {piece.get_statut_display()} » : {piece.resultat}")
    cle = _cle(cle_repartition_id, immeuble) if cle_repartition_id else None

    def nombre(valeur, champ, defaut=None):
        if valeur is None:
            return defaut
        try:
            return Decimal(str(valeur)).quantize(Decimal('0.01'))
        except ArithmeticError:
            raise ErreurOutil(f"{champ} : nombre attendu.")

    releves = []
    for numero, ligne in enumerate(lignes, start=1):
        if ligne.get('nature') not in NATURES_COPRO:
            raise ErreurOutil(f"ligne {numero} : nature parmi {', '.join(NATURES_COPRO)}.")
        releve = ReleveCopropriete(
            immeuble=immeuble, nature=NATURES_COPRO[ligne['nature']], cle_repartition=cle,
            date=_date_iso(ligne.get('date'), f"ligne {numero} date"),
            date_debut=_date_iso(ligne.get('date_debut'), f"ligne {numero} date_debut"),
            date_fin=_date_iso(ligne.get('date_fin'), f"ligne {numero} date_fin"),
            montant=nombre(ligne.get('montant'), f"ligne {numero} montant"),
            part_locative=nombre(ligne.get('part_locative'), f"ligne {numero} part_locative", Decimal('0')),
            fonds_travaux=nombre(ligne.get('fonds_travaux'), f"ligne {numero} fonds_travaux", Decimal('0')),
            locatif_reel_exercice=nombre(ligne.get('locatif_reel_exercice'),
                                         f"ligne {numero} locatif_reel_exercice"),
            libelle=(ligne.get('libelle') or '').strip()[:200])
        if releve.nature == 'SOLDE':
            releve.part_locative = Decimal('0')  # calculée à partir du total locatif réel
        if piece is not None:
            releve.justificatif.name = piece.fichier.name
        try:
            _valider(releve)
        except ErreurOutil as e:
            raise ErreurOutil(f"ligne {numero} : {e} Rien n'a été enregistré.")
        locatif = releve.part_locative or releve.nature == 'SOLDE'
        if locatif and cle is None and immeuble.locaux.count() != 1 and not immeuble.cles_repartition.filter(
                nom="Charges de copropriété").exists():
            noms = ", ".join(f"{c.pk} = {c.nom}" for c in immeuble.cles_repartition.all())
            raise ErreurOutil("cle_repartition_id obligatoire : ce bien a plusieurs locaux. Clés : "
                              f"{noms or 'aucune'}.")
        releve.save()
        releves.append(releve)

    for releve in releves:
        releve.refresh_from_db()
    resultat = [f"relevé n° {r.pk} {r.description} ({_euros(r.montant)} dont locatif "
                f"{_euros(r.part_locative)})" for r in releves]

    chemin_archive = ''
    if piece is not None:
        if archiver:
            premier = releves[0]
            nom = (syndic or 'Syndic').strip()[:60]
            chemin_archive = _archiver(
                immeuble,
                pieces.nom_archive(piece, premier.date, nom,
                                   f"Copropriété {premier.date_debut:%Y-%m-%d} au {premier.date_fin:%Y-%m-%d}",
                                   sum((r.montant for r in releves), Decimal('0'))),
                pieces.lire_contenu(piece), premier.date.year, type_archive)
            resultat.append(f"archivé dans « {chemin_archive} »")
        if syndic:
            piece.fournisseur = _retenir_fournisseur(
                syndic.strip()[:200], immeuble, '', 'COPROPRIETE', cle, '', releves[0].description[:200],
                None, releves[0].date, type_archive=type_archive)
        piece.statut = 'TRAITEE'
        piece.traitee_le = timezone.now()
        piece.immeuble = immeuble
        piece.depense = releves[0].depense
        piece.charge_fiscale = releves[0].charge
        piece.chemin_archive = chemin_archive
        piece.date_document = releves[0].date
        piece.montant = sum((r.montant for r in releves), Decimal('0'))
        piece.resultat = " ; ".join(resultat)
        piece.save()
    journal.info("Relevés de copropriété enregistrés par %s : %s", utilisateur, "; ".join(resultat))
    return {
        "releves": [_releve_resume(r) for r in releves],
        "resultat": " ; ".join(resultat),
        "archive": {
            "chemin": chemin_archive,
            "lien": _url(reverse('app_archives_fichier') + '?' + urlencode({'chemin': chemin_archive})),
        } if chemin_archive else None,
        "reste_a_traiter": PieceRecue.objects.filter(statut='A_TRAITER').count(),
    }


# --------------------------------------------------------------------------- e-mails

def _envoi_resume(envoi):
    return {
        "id": envoi.pk, "le": timezone.localtime(envoi.cree_le).strftime('%Y-%m-%d %H:%M'),
        "type": envoi.get_type_envoi_display(), "sujet": envoi.sujet, "destinataires": envoi.destinataires,
        "envoye": envoi.reussi, "erreur": envoi.erreur or None, "automatique": envoi.automatique,
        "bail_id": envoi.bail_id, "archive": envoi.chemin_archive or None,
    }


@outil(
    "envoyer_quittance", "Envoyer une quittance par e-mail au locataire",
    "Envoie tout de suite, depuis l'adresse Gmail réglée dans l'application, la quittance d'une période "
    "au(x) locataire(s) du bail (e-mails enregistrés), avec copie cachée à la personne si c'est réglé, "
    "puis l'archive dans le dossier du bien. « mois » : AAAA-MM du début de la période (pour un bail "
    "trimestriel, le premier mois du trimestre). Le locataire reçoit l'e-mail : n'envoyer qu'après "
    "accord explicite de la personne sur le bail et la période.",
    {"bail_id": ENTIER, "mois": {"type": "string", "description": "Mois AAAA-MM."}},
    requis=("bail_id", "mois"),
)
def envoyer_quittance(utilisateur, bail_id, mois):
    from . import envois

    bail = _bail(bail_id)
    try:
        periode = datetime.datetime.strptime(mois, '%Y-%m').date()
    except ValueError:
        raise ErreurOutil(f"mois invalide {mois!r} (format AAAA-MM).")
    reglages = Reglages.charger()
    if not envois.configure(reglages):
        raise ErreurOutil("L'envoi d'e-mails n'est pas réglé : page Réglages de l'application, section E-mails.")
    envoi = envois.envoyer_quittance(bail, periode, reglages)
    if not envoi.reussi:
        raise ErreurOutil(f"Quittance non envoyée : {envoi.erreur}")
    return {"envoi": _envoi_resume(envoi)}


@outil(
    "regler_quittance_automatique", "Activer ou arrêter la quittance automatique d'un bail",
    "Coche (actif=true) ou décoche la case « Quittance automatique » du bail : la quittance de chaque "
    "période part alors seule par e-mail au(x) locataire(s), le jour du mois choisi dans Réglages. "
    "Uniquement à la demande explicite de la personne.",
    {"bail_id": ENTIER, "actif": BOOLEEN}, requis=("bail_id", "actif"),
)
def regler_quittance_automatique(utilisateur, bail_id, actif):
    from . import envois

    bail = _bail(bail_id)
    bail.quittance_auto = actif
    bail.save(update_fields=['quittance_auto'])
    reglages = Reglages.charger()
    prochaine = envois.prochaine_quittance(bail, reglages) if actif else None
    remarques = []
    if actif and not envois.configure(reglages):
        remarques.append("L'envoi d'e-mails n'est pas encore réglé (page Réglages) : rien ne partira avant.")
    if actif and not envois._email_locataires(bail):
        remarques.append("Aucun e-mail de locataire n'est enregistré pour ce bail.")
    return {
        "bail_id": bail.pk, "quittance_automatique": bail.quittance_auto,
        "prochain_envoi": timezone.localtime(prochaine).strftime('%Y-%m-%d %H:%M') if prochaine else None,
        "remarques": remarques,
    }


@outil(
    "lister_envois", "E-mails envoyés par l'application",
    "Journal des derniers e-mails (quittances, rappels, tests), réussis ou non, et réglages d'envoi : "
    "adresse, jour des quittances, baux en quittance automatique avec leur prochain envoi.",
    {"limite": ENTIER}, lecture_seule=True,
)
def lister_envois(utilisateur, limite=20):
    from . import envois

    reglages = Reglages.charger()
    auto = Bail.objects.filter(quittance_auto=True, actif=True).select_related('local__immeuble')
    return {
        "envoi_regle": envois.configure(reglages),
        "adresse": reglages.email_adresse or None,
        "quittances": {"jour_du_mois": reglages.quittances_jour,
                       "heure": reglages.envois_heure.strftime('%H:%M'),
                       "copie_cachee": reglages.quittances_copie, "archivees": reglages.quittances_archiver},
        "rappels": {"actifs": reglages.rappels_actifs, "jour": reglages.get_rappels_jour_display()},
        "baux_en_quittance_automatique": [
            {"bail_id": b.pk, "immeuble": b.local.immeuble.nom, "porte": b.local.numero_porte,
             "prochain_envoi": (lambda d: timezone.localtime(d).strftime('%Y-%m-%d %H:%M') if d else None)(
                 envois.prochaine_quittance(b, reglages))}
            for b in auto
        ],
        "envois": [_envoi_resume(e) for e in EnvoiEmail.objects.all()[:max(1, min(limite, 100))]],
    }


# --------------------------------------------------------------------------- point comptable

@outil(
    "preparer_point_comptable", "Préparer le point trimestriel (TVA) au comptable",
    "Rassemble le trimestre (1 à 4) : factures classées (fournisseur, montant, payée ou non par le compte "
    "perso), relevés et autres documents, dépenses et charges saisies à la main, loyers soumis à TVA (hors "
    "taxe, TVA, TTC), nouveaux loyers, régularisations ; renvoie un lien (7 jours, connexion à "
    "l'application nécessaire) vers un ZIP de tous les justificatifs et des avis d'échéance, à déposer sur "
    "le portail du comptable, et un brouillon d'e-mail (objet et texte, sur le modèle habituel de la "
    "personne). Ensuite : montrer le brouillon, l'ajuster avec la personne, puis le créer comme BROUILLON "
    "dans sa boîte Gmail (connecteur Gmail) à l'adresse du comptable ; ne jamais l'envoyer soi-même. "
    "Pour déposer les justificatifs sur le portail du comptable avec le Chrome du NAS : "
    "preparer_depot_comptable. Une fois que la personne dit avoir envoyé l'e-mail : noter_point_comptable. "
    "Signaler les factures pas encore traitées.",
    {"annee": ENTIER, "trimestre": ENTIER}, requis=("annee", "trimestre"), lecture_seule=True,
)
def preparer_point_comptable(utilisateur, annee, trimestre):
    from . import comptable

    try:
        donnees = comptable.contenu(annee, trimestre)
    except comptable.ErreurComptable as e:
        raise ErreurOutil(str(e))
    reglages = Reglages.charger()
    lien = _url(reverse('app_point_comptable_zip', kwargs={'jeton': comptable.jeton(annee, trimestre)}))
    return {
        **donnees,
        "comptable": {"email": reglages.comptable_email, "nom": reglages.comptable_nom or None}
        if reglages.comptable_email else None,
        "remarque_comptable": None if reglages.comptable_email else (
            "Adresse du comptable non enregistrée : la demander à la personne (ou la trouver dans ses e-mails) "
            "et lui proposer de la noter dans Réglages."),
        "deja_note_envoye": reglages.point_comptable_dernier >= comptable.cle(annee, trimestre),
        "lien_zip": lien,
        "brouillon": comptable.brouillon(donnees, reglages.email_nom_expediteur),
    }


@outil(
    "noter_point_comptable", "Noter le point trimestriel comme envoyé",
    "À appeler quand la personne confirme avoir envoyé le point du trimestre au comptable : le rappel "
    "trimestriel s'arrête jusqu'au trimestre suivant.",
    {"annee": ENTIER, "trimestre": ENTIER}, requis=("annee", "trimestre"),
)
def noter_point_comptable(utilisateur, annee, trimestre):
    from . import comptable

    try:
        comptable.bornes(annee, trimestre)
    except comptable.ErreurComptable as e:
        raise ErreurOutil(str(e))
    reglages = Reglages.charger()
    valeur = comptable.cle(annee, trimestre)
    if valeur > reglages.point_comptable_dernier:
        reglages.point_comptable_dernier = valeur
        reglages.save(update_fields=['point_comptable_dernier'])
    return {"dernier_trimestre_envoye": reglages.point_comptable_dernier}



# --------------------------------------------------------------------------- Chrome du NAS

def _erreur_chrome(fonction, *args):
    from . import chrome
    try:
        return fonction(*args)
    except chrome.ErreurChrome as e:
        raise ErreurOutil(str(e))


@outil(
    "lister_telechargements_chrome", "Fichiers téléchargés dans le Chrome du NAS",
    "Liste les fichiers récents (PDF, images, CSV) du dossier des téléchargements du Chrome du NAS, celui "
    "que Claude pilote avec le connecteur « Chrome du NAS » : après avoir téléchargé des factures ou un "
    "relevé sur le site de la banque ou du fournisseur (la personne s'y est connectée elle-même), les "
    "retrouver ici puis les faire entrer avec importer_telechargements_chrome. deja_importe_piece_id : "
    "fichier déjà reçu (même contenu).",
    {"jours": ENTIER}, lecture_seule=True,
)
def lister_telechargements_chrome(utilisateur, jours=14):
    from . import chrome
    fichiers = _erreur_chrome(chrome.lister_telechargements, max(1, min(jours, 365)))
    return {"jours": jours, "nombre": len(fichiers), "fichiers": fichiers}


@outil(
    "importer_telechargements_chrome", "Faire entrer des téléchargements dans les factures reçues",
    "Copie les fichiers choisis (noms exacts de lister_telechargements_chrome) dans la boîte de réception "
    "de l'application, comme une photo envoyée depuis le téléphone (un fichier déjà reçu n'est pas "
    "dupliqué). Ensuite : lire_piece puis classer_facture ou, pour un relevé, operations_attendues et "
    "classer_document. note : remarque gardée avec chaque pièce.",
    {"noms": {"type": "array", "items": {"type": "string"}}, "note": TEXTE}, requis=("noms",),
)
def importer_telechargements_chrome(utilisateur, noms, note=''):
    from . import chrome
    if not noms or not all(isinstance(nom, str) for nom in noms):
        raise ErreurOutil("noms : au moins un nom de fichier (texte).")
    resultats = _erreur_chrome(chrome.importer, noms[:50], note)
    return {"importes": resultats,
            "a_traiter": PieceRecue.objects.filter(statut='A_TRAITER').count()}


@outil(
    "preparer_depot_comptable", "Préparer les fichiers à déposer sur le portail du comptable",
    "Copie les justificatifs d'un trimestre (les mêmes que le ZIP de preparer_point_comptable : factures, "
    "documents, avis d'échéance) dans le dossier d'échange avec le Chrome du NAS, et renvoie leurs chemins "
    "tels que le pont les voit (/app/a-deposer/AAAA-Tn/...). Ensuite, avec le connecteur Chrome du NAS : "
    "ouvrir le portail du comptable (la personne y est connectée), lancer le dépôt, donner ces chemins à "
    "l'outil de dépôt de fichiers (browser_file_upload), et laisser la personne vérifier et valider "
    "l'envoi. Refaire l'appel remplace la version précédente du trimestre.",
    {"annee": ENTIER, "trimestre": ENTIER}, requis=("annee", "trimestre"),
)
def preparer_depot_comptable(utilisateur, annee, trimestre):
    from . import chrome, comptable
    try:
        comptable.bornes(annee, trimestre)
    except comptable.ErreurComptable as e:
        raise ErreurOutil(str(e))
    fichiers = _erreur_chrome(chrome.preparer_depot, annee, trimestre)
    return {"trimestre": comptable.cle(annee, trimestre), "nombre": len(fichiers), "fichiers": fichiers,
            "chemins_pour_le_depot": [f["chemin_pont"] for f in fichiers]}


# --------------------------------------------------------------------------- toutes les données

def _erreur_donnees(fonction, *args, **kwargs):
    from . import mcp_donnees
    try:
        return fonction(*args, **kwargs)
    except mcp_donnees.ErreurDonnees as e:
        raise ErreurOutil(str(e))


def _types_de_fiches():
    from . import mcp_donnees
    return list(mcp_donnees.TYPES)


@outil(
    "decrire_donnees", "Types de fiches et leurs champs",
    "Sans « type » : la liste des types de fiches que Claude peut lire, créer, modifier ou supprimer "
    "(propriétaire, immeuble, local, bail, tarification, occupant, clé de répartition, quote-part, "
    "dépense, consommation, ajustement, régularisation, crédit, échéance de crédit, estimation, charge "
    "fiscale, amortissement, vacance), avec leur « parent ». Avec « type » : ses champs (type, obligatoire, "
    "choix possibles avec leurs codes, références vers d'autres fiches). À lire avant enregistrer_objet.",
    {"type": {"type": "string", "enum": _types_de_fiches()}}, lecture_seule=True,
)
def decrire_donnees(utilisateur, type=None):
    from . import mcp_donnees
    return _erreur_donnees(mcp_donnees.decrire, type)


@outil(
    "lister_objets", "Lister des fiches",
    "Fiches d'un type, avec leur identifiant et la valeur de chaque champ ; « filtres » = égalité sur des "
    "champs, ex. {\"immeuble\": 3} pour les clés de répartition d'un immeuble, {\"cle\": 5} pour les "
    "quote-parts d'une clé, {\"credit\": 2, \"payee\": false} pour les échéances non payées, "
    "{\"credit\": 2, \"date_echeance\": \"2026-12-10\"} pour une échéance précise.",
    {"type": {"type": "string", "enum": _types_de_fiches()}, "filtres": {"type": "object"}, "limite": ENTIER},
    requis=("type",), lecture_seule=True,
)
def lister_objets(utilisateur, type, filtres=None, limite=100):
    from . import mcp_donnees
    return _erreur_donnees(mcp_donnees.lister, type, filtres, max(1, min(limite, 500)))


@outil(
    "enregistrer_objet", "Créer ou modifier une fiche",
    "Sans « id » : crée une fiche de ce type avec « valeurs » (champs obligatoires de decrire_donnees). "
    "Avec « id » : modifie la fiche, seuls les champs donnés changent. Mêmes contrôles que l'application "
    "(dates, chevauchement de tarifications, clé du bon immeuble...) : en cas de refus, rien n'est "
    "enregistré et le message dit pourquoi. Références : identifiant de la fiche visée ; choix : le code ; "
    "dates AAAA-MM-JJ ; montants en nombre. Le parent (immeuble d'un local, bail d'une tarification...) ne "
    "change pas après la création. Annoncer chaque création ou modification ; demander l'accord avant tout "
    "changement qui touche les loyers, les baux ou l'argent des locataires.",
    {"type": {"type": "string", "enum": _types_de_fiches()}, "id": ENTIER, "valeurs": {"type": "object"}},
    requis=("type", "valeurs"),
)
def enregistrer_objet(utilisateur, type, valeurs, id=None):
    from . import mcp_donnees
    resultat = _erreur_donnees(mcp_donnees.enregistrer, type, valeurs, id)
    journal.info("Fiche %s %s par %s : %s", type, resultat["action"], utilisateur, resultat["fiche"]["id"])
    return resultat


@outil(
    "supprimer_objet", "Supprimer une fiche",
    "En deux temps. Sans confirmer (ou confirmer=false) : rien n'est supprimé, l'outil indique tout ce qui "
    "disparaîtrait avec la fiche (ex. un bail emporte ses tarifications, occupants, régularisations). "
    "Montrer cette liste à la personne ; seulement si elle confirme explicitement, recommencer avec "
    "confirmer=true. Les fichiers des archives du NAS ne sont jamais touchés.",
    {"type": {"type": "string", "enum": _types_de_fiches()}, "id": ENTIER, "confirmer": BOOLEEN},
    requis=("type", "id"), destructif=True,
)
def supprimer_objet(utilisateur, type, id, confirmer=False):
    from . import mcp_donnees
    resultat = _erreur_donnees(mcp_donnees.supprimer, type, id, confirmer)
    if resultat["supprime"]:
        journal.info("Fiche %s n° %s supprimée par %s", type, id, utilisateur)
    return resultat
