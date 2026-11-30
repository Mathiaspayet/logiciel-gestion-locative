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
import contextvars
import datetime
import json
import logging
from decimal import Decimal
from urllib.parse import urlencode

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import archives, documents
from .calculators import BailCalculator
from .models import Bail, Immeuble, Regularisation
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


OUTILS = {}

# Petits raccourcis pour écrire les paramètres attendus (JSON Schema).
ENTIER = {"type": "integer"}
TEXTE = {"type": "string"}
BOOLEEN = {"type": "boolean"}
NOMBRE = {"type": "number"}
DATE = {"type": "string", "description": "Date au format AAAA-MM-JJ."}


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
    texte = resultat if isinstance(resultat, str) else json.dumps(resultat, ensure_ascii=False, default=_en_json)
    return {"content": [{"type": "text", "text": texte}], "isError": False}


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


def _erreur_archives(fonction, *args):
    try:
        return fonction(*args)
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
    "ajustements et alertes sur les tarifications.",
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
             "provisions": r.montant_provisions, "solde": r.solde, "payee": r.payee,
             "date_paiement": r.date_paiement}
            for r in bail.regularisations.all()
        ],
        "ajustements": [
            {"date": a.date, "libelle": a.libelle, "montant": a.montant} for a in bail.ajustements.all()
        ],
        "alertes": BailCalculator.alertes_tarifications(bail, aujourd_hui),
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
            "assurance_emprunt": bilan['charges']['assurance_emprunt'],
            "resultat_foncier": bilan['resultat']['resultat_foncier'],
            "note": "Loyers théoriques (dus d'après les tarifications), pas les loyers encaissés.",
        },
    }


@outil(
    "lister_alertes", "Ce qui demande une action",
    "Liste les points à traiter : jours sans tarification, révisions de loyer possibles (tarification "
    "en vigueur depuis plus d'un an avec un indice), locataires sans e-mail, régularisations non "
    "payées, biens sans dossier d'archives, sauvegardes qui ne se font plus.",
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
            alertes.append({**reference, "type": "contact", "message": "Aucun e-mail de locataire enregistré."})

    for regul in Regularisation.objects.select_related('bail__local__immeuble').filter(payee=False):
        alertes.append({
            "bail_id": regul.bail_id, "immeuble": regul.bail.local.immeuble.nom,
            "porte": regul.bail.local.numero_porte, "type": "regularisation",
            "message": (f"Régularisation du {regul.date_debut.strftime('%d/%m/%Y')} au "
                        f"{regul.date_fin.strftime('%d/%m/%Y')} non marquée payée (solde {regul.solde} €)."),
        })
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
    "enregistré dans le dossier d'archives du bien. "
    "type=quittance ou avis_echeance : « mois » = liste de mois AAAA-MM (un PDF, une page par période ; "
    "montants au prorata en cas d'entrée, de sortie ou de révision en cours de période ; pour un bail "
    "trimestriel, donner le premier mois de chaque trimestre). "
    "type=regularisation : date_debut et date_fin ; enregistrer_regularisation=true l'ajoute aussi à "
    "l'historique du bail (à demander explicitement à la personne). "
    "type=revision_loyer : nouvel_indice, trimestre (ex. « T3 2026 ») et date_application ; produit le "
    "courrier seulement, sans créer la nouvelle tarification.",
    {
        "type": {"type": "string", "enum": list(documents.TYPES)},
        "bail_id": ENTIER,
        "mois": {"type": "array", "items": {"type": "string"}, "description": "Mois au format AAAA-MM."},
        "date_debut": DATE, "date_fin": DATE,
        "enregistrer_regularisation": BOOLEEN,
        "nouvel_indice": NOMBRE, "trimestre": TEXTE, "date_application": DATE,
        "archiver": {"type": "boolean", "description": "Enregistrer aussi le PDF dans le dossier d'archives du bien."},
    },
    requis=("type", "bail_id"),
)
def preparer_document(utilisateur, type, bail_id, mois=None, date_debut=None, date_fin=None,
                      enregistrer_regularisation=False, nouvel_indice=None, trimestre=None,
                      date_application=None, archiver=False):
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

    chemin_archive = None
    if archiver:
        chemin_archive = _erreur_archives(
            archives.enregistrer_nouveau_fichier, document['bail'].local.immeuble,
            document['nom_fichier'], document['pdf'])

    lien = _url(reverse('app_document_lien', kwargs={'jeton': documents.jeton_de_lien(params)}))
    return {
        "document": document['nom_fichier'],
        "bail_id": bail_id,
        "montants": document['resume'],
        "lien_telechargement": lien,
        "archive": {
            "chemin": chemin_archive,
            "lien": _url(reverse('app_archives_fichier') + '?' + urlencode({'chemin': chemin_archive})),
        } if chemin_archive else None,
    }


# --------------------------------------------------------------------------- archives du NAS

@outil(
    "explorer_archives", "Parcourir les archives du NAS",
    "Liste les sous-dossiers et fichiers d'un dossier des archives (lecture seule). chemin vide = racine. "
    "Indique aussi quel dossier est choisi pour chaque immeuble.",
    {"chemin": {"type": "string", "description": "Chemin relatif à la racine des archives, ex. « Appart A/Factures »."}},
    lecture_seule=True,
)
def explorer_archives(utilisateur, chemin=''):
    contenu = _erreur_archives(archives.lister, chemin)
    contenu["dossiers_choisis"] = [
        {"immeuble_id": i.pk, "immeuble": i.nom, "dossier": i.dossier_archives or None}
        for i in Immeuble.objects.order_by('nom')
    ]
    return contenu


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
