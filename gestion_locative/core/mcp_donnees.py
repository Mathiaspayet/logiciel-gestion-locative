"""
Accès générique du connecteur Claude aux données de l'application.

Plutôt qu'un outil par type de fiche, quatre outils (dans mcp_outils.py) :
décrire, lister, enregistrer (créer ou modifier), supprimer. Ils passent par
les MÊMES formulaires que l'interface /app/ (core/forms.py) : mêmes champs,
mêmes contrôles (dates cohérentes, pas de chevauchement de tarifications, clé
de répartition du bon immeuble...), et les mêmes effets annexes (échéancier
d'un crédit recalculé, justificatif effacé seulement s'il ne sert plus).

Règles :
- le « parent » d'une fiche (l'immeuble d'un local, le bail d'une
  tarification...) se choisit à la création et ne change plus ensuite, comme
  dans l'interface ;
- les fichiers (justificatifs) ne passent pas par ici : ils arrivent par la
  page Factures et classer_facture ;
- une suppression se fait en deux temps : d'abord la liste de tout ce qui
  disparaîtrait avec la fiche, puis la suppression après confirmation.
"""
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Callable, Optional

from django import forms as django_forms
from django.db import models as django_models
from django.db import transaction
from django.db.models.deletion import Collector
from django.forms.models import model_to_dict, modelform_factory

from . import forms as f
from . import models as m


class ErreurDonnees(Exception):
    """Erreur expliquée en français, renvoyée à Claude."""


@dataclass
class TypeDeFiche:
    modele: type
    formulaire: type
    libelle: str
    explication: str
    parent: Optional[str] = None
    exclus: tuple = ()
    creation: bool = True
    suppression: bool = True
    # Arguments propres au formulaire (ex. immeuble=... pour limiter les choix).
    arguments: Callable = field(default=lambda instance, valeurs: {})
    # Appelé après l'enregistrement : (objet, formulaire, cree) -> texte ou None
    apres: Optional[Callable] = None
    # Informations en plus dans les fiches listées (champs calculés, en lecture seule).
    complement: Optional[Callable] = None
    # Avant une suppression : objet -> message (suppression refusée) ou None.
    verification_suppression: Optional[Callable] = None
    # Après une suppression, dans la même transaction : objet -> texte ou None.
    apres_suppression: Optional[Callable] = None
    # Champs en lecture seule utilisables en plus comme filtres de lister().
    filtres: tuple = ()


def _immeuble_de(objet_ou_id, modele=m.Immeuble):
    if objet_ou_id in (None, ''):
        return None
    if isinstance(objet_ou_id, modele):
        return objet_ou_id
    return modele.objects.filter(pk=objet_ou_id).first()


def _args_depense(instance, valeurs):
    immeuble = instance.immeuble if instance.pk else _immeuble_de(valeurs.get('immeuble'))
    return {'immeuble': immeuble} if immeuble else {}


def _args_quote_part(instance, valeurs):
    cle = instance.cle if instance.pk else _immeuble_de(valeurs.get('cle'), m.CleRepartition)
    return {'cle': cle} if cle else {}


def _args_par_local(instance, valeurs):
    local = instance.local if instance.pk else _immeuble_de(valeurs.get('local'), m.Local)
    return {'immeuble': local.immeuble} if local else {}


def _apres_credit(credit, formulaire, cree):
    """Comme l'interface : l'échéancier suit les conditions du prêt."""
    from .patrimoine_calculators import CreditGenerator

    changees = set(formulaire.changed_data) & set(CreditGenerator.CHAMPS_ECHEANCIER)
    if cree or changees or not credit.echeances.exists():
        nombre = CreditGenerator(credit).creer_echeances_en_base()
        return f"Échéancier recalculé ({nombre} échéances ; celles marquées payées sont conservées)."
    return None


def _recalculer_echeancier(credit):
    """Recalcule l'échéancier d'un crédit (échéances payées conservées) ; une
    impossibilité annule tout (ErreurDonnees, dans la transaction)."""
    from .patrimoine_calculators import CreditGenerator, ErreurEcheancier

    try:
        nombre = CreditGenerator(credit).creer_echeances_en_base()
    except ErreurEcheancier as erreur:
        raise ErreurDonnees(f"Rien n'a été enregistré. {erreur}")
    return f"Échéancier du crédit recalculé ({nombre} échéances ; celles marquées payées sont conservées)."


def _verifier_suppression_recalage(recalage):
    from .patrimoine_calculators import CreditGenerator
    impossible = CreditGenerator.suppression_recalage_impossible(recalage)
    return f"Suppression impossible : {impossible}" if impossible else None


def _complement_recalage(recalage):
    """Restant dû calculé par l'application à cette échéance, juste avant d'être
    remplacé par celui de la banque, et l'écart (banque - calcul)."""
    from .patrimoine_calculators import CreditGenerator, ErreurEcheancier

    try:
        lignes = CreditGenerator(recalage.credit).generer_echeancier()
    except ErreurEcheancier:
        return {}
    for ligne in lignes:
        if ligne['date_echeance'] == recalage.date and 'recalage' in ligne:
            return {"capital_restant_du_calcule": str(ligne['recalage']['capital_restant_du_calcule']),
                    "ecart": str(ligne['recalage']['ecart'])}
    return {}


def _complement_credit(credit):
    mensualite, origine = credit.mensualite_et_origine()
    calculee = credit.mensualite_calculee if credit.type_credit == 'AMORTISSABLE' else None
    return {"mensualite_calculee": f"{Decimal(calculee):.2f}" if calculee is not None else None,
            "mensualite_en_vigueur_hors_assurance": f"{Decimal(mensualite):.2f}", "origine_mensualite": origine,
            "date_fin": credit.date_fin.isoformat(), "date_fin_prevue": credit.date_fin_prevue.isoformat(),
            "recalages": credit.recalages.count()}


TYPES = {
    'proprietaire': TypeDeFiche(
        m.Proprietaire, f.ProprietaireForm, "Propriétaire / bailleur",
        "Personne ou société (SCI) qui possède des immeubles ; apparaît sur les documents."),
    'immeuble': TypeDeFiche(
        m.Immeuble, f.ImmeubleForm, "Immeuble (bien)",
        "Un bien : adresse, propriétaire, achat, régime fiscal, dossier d'archives."),
    'local': TypeDeFiche(
        m.Local, f.LocalForm, "Local (logement, commerce...)",
        "Une partie louable d'un immeuble : porte, étage, surface, type.", parent='immeuble'),
    'bail': TypeDeFiche(
        m.Bail, f.BailForm, "Bail",
        "Location d'un local : dates, charges (provision ou forfait), fréquence, dépôt, TVA, quittance "
        "automatique. Le loyer est dans les tarifications.", parent='local'),
    'tarification': TypeDeFiche(
        m.BailTarification, f.BailTarificationForm, "Tarification (loyer en vigueur)",
        "Loyer HC, charges et taxes d'un bail sur une période ; les périodes d'un même bail ne se "
        "chevauchent pas (fermer l'ancienne avec date_fin avant d'en créer une nouvelle).", parent='bail'),
    'occupant': TypeDeFiche(
        m.Occupant, f.OccupantForm, "Occupant",
        "Locataire, colocataire ou garant d'un bail (e-mail utilisé pour les quittances).", parent='bail'),
    'cle_repartition': TypeDeFiche(
        m.CleRepartition, f.CleRepartitionForm, "Clé de répartition",
        "Règle de partage d'un type de charge entre les locaux d'un immeuble : tantièmes, surface, "
        "consommation (eau : prix réel tiré des factures portant leurs m³, reste du compteur général "
        "facturé à local_du_reste)... Les parts de chaque local sont des quote_part.", parent='immeuble',
        arguments=_args_depense),
    'quote_part': TypeDeFiche(
        m.QuotePart, f.QuotePartForm, "Quote-part (part d'un local dans une clé)",
        "Valeur d'un local pour une clé de répartition (tantièmes, m²...).", parent='cle',
        arguments=_args_quote_part),
    'depense': TypeDeFiche(
        m.Depense, f.DepenseForm, "Dépense à répartir",
        "Facture payée par le propriétaire, répartie entre les locataires par sa clé de répartition "
        "dans les régularisations. Facture d'eau : clé au mode consommation, période (date_debut, "
        "date_fin) et volume_m3 du compteur général. (Pour une facture reçue en photo : classer_facture.)",
        parent='immeuble', exclus=('justificatif',), arguments=_args_depense),
    'consommation': TypeDeFiche(
        m.Consommation, f.ConsommationForm, "Relevé de consommation",
        "Index d'un compteur pour un local (clé de répartition au mode consommation).",
        parent='local', arguments=_args_par_local),
    'ajustement': TypeDeFiche(
        m.Ajustement, f.AjustementForm, "Ajustement de régularisation",
        "Ligne ajoutée à la régularisation d'un bail (négative pour une déduction).", parent='bail'),
    'regularisation': TypeDeFiche(
        m.Regularisation, f.RegularisationForm, "Régularisation (historique)",
        "Résultat d'une régularisation de charges enregistrée ; « payee » à cocher quand elle est réglée. "
        "(Pour la calculer : preparer_document type regularisation.)", parent='bail'),
    'credit': TypeDeFiche(
        m.CreditImmobilier, f.CreditImmobilierForm, "Crédit immobilier",
        "Prêt d'un immeuble ; son échéancier est recalculé quand ses conditions changent. "
        "mensualite_imposee (facultatif, amortissable) : mensualité hors assurance exacte de la banque, "
        "utilisée dès la 1re échéance à la place de la mensualité calculée. Pour caler l'échéancier sur "
        "les chiffres réels de la banque : recalage_credit ; intérêts d'une année d'après l'attestation "
        "fiscale : interets_reels_credit.",
        parent='immeuble', apres=_apres_credit, complement=_complement_credit),
    'echeance_credit': TypeDeFiche(
        m.EcheanceCredit, modelform_factory(m.EcheanceCredit, fields=['payee', 'date_paiement']),
        "Échéance de crédit",
        "Ligne de l'échéancier (calculée) : seuls « payee » et « date_paiement » se modifient. "
        "interets + capital_rembourse = mensualité hors assurance (sauf dernière échéance, ajustée).",
        parent='credit', creation=False, suppression=False, filtres=('numero_echeance', 'date_echeance'),
        complement=lambda e: {"credit": e.credit_id, "numero_echeance": e.numero_echeance,
                              "date_echeance": e.date_echeance.isoformat(),
                              "interets": str(e.interets),
                              "capital_rembourse": str(e.capital_rembourse),
                              "assurance": str(e.assurance),
                              "mensualite_totale": str(e.mensualite_totale),
                              "capital_restant_du": str(e.capital_restant_du)}),
    'recalage_credit': TypeDeFiche(
        m.RecalageCredit, f.RecalageCreditForm, "Recalage de crédit (chiffres réels de la banque)",
        "À une échéance (date EXACTE d'une échéance du crédit), le capital restant dû calculé est remplacé "
        "par celui de la banque (capital_restant_du_reel, après cette échéance) ; mensualite_hors_assurance "
        "(facultatif) : mensualité de la banque à partir de cette échéance. Ensuite : intérêts = restant dû x "
        "taux / 12 arrondi au centime, capital = mensualité - intérêts, jusqu'à un restant dû nul (dernière "
        "échéance ajustée). Crédit amortissable seulement. L'échéancier est recalculé à chaque création, "
        "modification ou suppression (échéances payées conservées). En plus : capital_restant_du_calcule "
        "et ecart (banque - calcul) à cette échéance.",
        parent='credit', apres=lambda r, formulaire, cree: _recalculer_echeancier(r.credit),
        complement=_complement_recalage,
        verification_suppression=_verifier_suppression_recalage,
        apres_suppression=lambda r: _recalculer_echeancier(r.credit)),
    'interets_reels_credit': TypeDeFiche(
        m.InteretsReelsCredit, f.InteretsReelsCreditForm, "Intérêts réels d'une année (attestation fiscale)",
        "Intérêts d'emprunt d'une année d'après l'attestation fiscale de la banque (hors assurance) : ils "
        "remplacent, pour ce crédit et cette année, les intérêts calculés par l'échéancier dans le bilan "
        "fiscal (l'assurance reste calculée). Une seule fiche par crédit et par année.",
        parent='credit'),
    'estimation': TypeDeFiche(
        m.EstimationValeur, f.EstimationValeurForm, "Estimation de valeur",
        "Valeur estimée d'un immeuble à une date.", parent='immeuble'),
    'charge_fiscale': TypeDeFiche(
        m.ChargeFiscale, f.ChargeFiscaleForm, "Charge non récupérable (propriétaire)",
        "Facture payée par le propriétaire et jamais refacturée aux locataires (taxe foncière hors ordures "
        "ménagères, assurance PNO, travaux, frais comptables...) : reprise dans le bilan fiscal et dans le "
        "point trimestriel au comptable (trimestre de date_facture ; annee = année fiscale, par défaut "
        "celle de la facture).",
        parent='immeuble', exclus=('justificatif',)),
    'releve_copropriete': TypeDeFiche(
        m.ReleveCopropriete, f.ReleveCoproprieteForm, "Relevé de copropriété (syndic)",
        "Ligne du compte du syndic : appel de provisions, appel de travaux ou solde d'exercice. Découpée "
        "automatiquement en dépense à répartir (part_locative), charge « fonds de travaux » et charge de "
        "copropriété non récupérable (le reste) ; ces fiches se modifient ici, pas directement. Solde : "
        "montant négatif s'il est en faveur du propriétaire, locatif_reel_exercice = total locatif du "
        "décompte annuel. (Avec une pièce reçue : classer_releve_copropriete.)",
        parent='immeuble', exclus=('justificatif',), arguments=_args_depense,
        complement=lambda r: {"non_recuperable": str(r.non_locatif), "depense": r.depense_id,
                              "charge_fiscale": r.charge_id, "charge_fonds_travaux": r.charge_fonds_id}),
    'amortissement': TypeDeFiche(
        m.Amortissement, f.AmortissementForm, "Amortissement (LMNP)",
        "Bien ou travaux amortis sur plusieurs années.", parent='immeuble'),
    'vacance': TypeDeFiche(
        m.VacanceLocative, f.VacanceLocativeForm, "Vacance locative",
        "Période où un local est vide (date_fin vide : encore vacant).", parent='local',
        arguments=_args_par_local),
}

# Modèle -> nom du type, pour décrire les références entre fiches.
NOM_DU_MODELE = {definition.modele: nom for nom, definition in TYPES.items()}


def _type(nom):
    if nom not in TYPES:
        raise ErreurDonnees(f"Type inconnu : {nom!r}. Types possibles : {', '.join(TYPES)}.")
    return TYPES[nom]


def _formulaire(definition, instance, donnees=None, valeurs=None):
    formulaire = definition.formulaire(
        donnees, instance=instance, **definition.arguments(instance, valeurs or {}))
    for nom in definition.exclus:
        formulaire.fields.pop(nom, None)
    return formulaire


# --------------------------------------------------------------------------- décrire

def _description_champ(nom, champ):
    description = {"nom": nom, "libelle": str(champ.label or nom), "obligatoire": champ.required}
    if isinstance(champ, django_forms.ModelChoiceField):
        cible = champ.queryset.model
        description["type"] = "référence"
        description["vers"] = NOM_DU_MODELE.get(cible, cible._meta.verbose_name)
    elif isinstance(champ, django_forms.TypedChoiceField) or isinstance(champ, django_forms.ChoiceField):
        description["type"] = "choix"
        description["choix"] = {str(code): str(texte) for code, texte in champ.choices if code != ''}
    elif isinstance(champ, django_forms.BooleanField):
        description["type"] = "oui/non"
    elif isinstance(champ, django_forms.DateField):
        description["type"] = "date (AAAA-MM-JJ)"
    elif isinstance(champ, django_forms.DecimalField):
        description["type"] = "nombre décimal"
    elif isinstance(champ, django_forms.IntegerField):
        description["type"] = "nombre entier"
    elif isinstance(champ, django_forms.EmailField):
        description["type"] = "e-mail"
    else:
        description["type"] = "texte"
        if getattr(champ, 'max_length', None):
            description["longueur_max"] = champ.max_length
    if champ.help_text:
        description["aide"] = str(champ.help_text)
    return description


def decrire(nom=None):
    if nom is None:
        return {
            "types": [
                {"type": nom_type, "libelle": d.libelle, "explication": d.explication,
                 "parent": d.parent, "creation": d.creation, "suppression": d.suppression}
                for nom_type, d in TYPES.items()
            ],
        }
    definition = _type(nom)
    formulaire = _formulaire(definition, definition.modele())
    return {
        "type": nom, "libelle": definition.libelle, "explication": definition.explication,
        "parent": definition.parent, "creation": definition.creation, "suppression": definition.suppression,
        "champs": [_description_champ(n, c) for n, c in formulaire.fields.items()],
    }


# --------------------------------------------------------------------------- lister

def _valeur_lisible(valeur):
    if isinstance(valeur, Decimal):
        return str(valeur)
    if isinstance(valeur, (datetime.date, datetime.datetime)):
        return valeur.isoformat()
    return valeur


def fiche(nom, objet):
    definition = _type(nom)
    champs = [n for n in _formulaire(definition, objet).fields]
    donnees = model_to_dict(objet, fields=champs)
    resultat = {"id": objet.pk, "resume": str(objet), **{k: _valeur_lisible(v) for k, v in donnees.items()}}
    if definition.complement:
        resultat.update(definition.complement(objet))
    return resultat


def lister(nom, filtres=None, limite=100):
    definition = _type(nom)
    filtres = filtres or {}
    autorises = set(_formulaire(definition, definition.modele()).fields) | {'id'} | set(definition.filtres)
    if definition.parent:
        autorises.add(definition.parent)
    inconnus = set(filtres) - autorises
    if inconnus:
        raise ErreurDonnees(f"Filtre(s) inconnu(s) : {', '.join(sorted(inconnus))} "
                            f"(possibles : {', '.join(sorted(autorises))}).")
    requete = definition.modele.objects.filter(**filtres).order_by('pk')
    total = requete.count()
    return {"type": nom, "nombre": total, "liste_tronquee": total > limite,
            "fiches": [fiche(nom, o) for o in requete[:limite]]}


# --------------------------------------------------------------------------- enregistrer

def _en_valeur_de_formulaire(valeur):
    """JSON -> valeur comprise par un champ de formulaire (nombres sans arrondi binaire)."""
    if isinstance(valeur, float):
        return repr(valeur)
    return valeur


def _erreurs(formulaire):
    morceaux = []
    for champ, messages in formulaire.errors.items():
        nom = "général" if champ == '__all__' else champ
        morceaux.append(f"{nom} : {' '.join(str(x) for x in messages)}")
    return " ; ".join(morceaux)


def _tenue_par_un_releve(objet):
    """Refuse de toucher une dépense ou une charge créée par un relevé de copropriété."""
    if isinstance(objet, m.Depense):
        releve = m.ReleveCopropriete.objects.filter(depense=objet).first()
    elif isinstance(objet, m.ChargeFiscale):
        releve = m.ReleveCopropriete.objects.filter(
            django_models.Q(charge=objet) | django_models.Q(charge_fonds=objet)).first()
    else:
        return
    if releve:
        raise ErreurDonnees(
            f"Cette fiche est tenue à jour par le relevé de copropriété n° {releve.pk} "
            f"({releve.description}) : modifier ou supprimer ce relevé (type releve_copropriete).")


def enregistrer(nom, valeurs, identifiant=None):
    """Crée (sans identifiant) ou modifie une fiche ; seuls les champs donnés changent.

    Returns:
        dict : action, fiche, remarque
    """
    definition = _type(nom)
    valeurs = dict(valeurs or {})
    if identifiant is None:
        if not definition.creation:
            raise ErreurDonnees(f"Les fiches « {definition.libelle} » ne se créent pas à la main.")
        instance = definition.modele()
    else:
        instance = definition.modele.objects.filter(pk=identifiant).first()
        if instance is None:
            raise ErreurDonnees(f"{definition.libelle} n° {identifiant} introuvable.")
        _tenue_par_un_releve(instance)
        if definition.parent and definition.parent in valeurs:
            actuel = getattr(instance, f"{definition.parent}_id")
            if valeurs[definition.parent] not in (actuel, str(actuel)):
                raise ErreurDonnees(
                    f"« {definition.parent} » ne se change pas sur une fiche existante : créer une "
                    "nouvelle fiche au bon endroit, puis supprimer l'ancienne.")

    champs = list(_formulaire(definition, instance, valeurs=valeurs).fields)
    inconnus = set(valeurs) - set(champs)
    if inconnus:
        raise ErreurDonnees(f"Champ(s) inconnu(s) pour {nom} : {', '.join(sorted(inconnus))} "
                            f"(voir decrire_donnees).")

    donnees = model_to_dict(instance, fields=champs) if instance.pk else {}
    donnees.update({k: _en_valeur_de_formulaire(v) for k, v in valeurs.items()})
    formulaire = _formulaire(definition, instance, donnees, valeurs)
    if not formulaire.is_valid():
        raise ErreurDonnees(f"Rien n'a été enregistré. {_erreurs(formulaire)}")

    cree = instance.pk is None
    with transaction.atomic():
        objet = formulaire.save()
        remarque = definition.apres(objet, formulaire, cree) if definition.apres else None
    return {"action": "créée" if cree else "modifiée", "fiche": fiche(nom, objet), "remarque": remarque,
            "champs_modifies": formulaire.changed_data if not cree else None}


# --------------------------------------------------------------------------- supprimer

def _consequences(objet):
    collecteur = Collector(using='default')
    collecteur.collect([objet])
    comptes = {}
    for modele, instances in collecteur.data.items():
        comptes[modele] = comptes.get(modele, 0) + len(instances)
    for requete in collecteur.fast_deletes:
        nombre = requete.count()
        if nombre:
            comptes[requete.model] = comptes.get(requete.model, 0) + nombre
    comptes[type(objet)] = comptes.get(type(objet), 1) - 1  # l'objet lui-même
    return {str(modele._meta.verbose_name_plural): n for modele, n in comptes.items() if n}


def _fichiers_a_effacer(objet):
    """Justificatif d'une dépense ou charge : effacé du disque s'il ne sert plus à rien d'autre."""
    justificatif = getattr(objet, 'justificatif', None)
    if justificatif and not m.fichier_encore_utilise(justificatif.name, sauf=objet):
        return justificatif
    return None


def supprimer(nom, identifiant, confirmer=False):
    definition = _type(nom)
    if not definition.suppression:
        raise ErreurDonnees(f"Les fiches « {definition.libelle} » ne se suppriment pas à la main.")
    objet = definition.modele.objects.filter(pk=identifiant).first()
    if objet is None:
        raise ErreurDonnees(f"{definition.libelle} n° {identifiant} introuvable.")
    _tenue_par_un_releve(objet)
    if definition.verification_suppression:
        impossible = definition.verification_suppression(objet)
        if impossible:
            raise ErreurDonnees(f"Rien n'a été supprimé. {impossible}")
    consequences = _consequences(objet)
    if not confirmer:
        return {"supprime": False, "fiche": fiche(nom, objet), "supprimerait_aussi": consequences,
                "message": "Rien n'a été supprimé. Montrer ceci à la personne ; si elle confirme, "
                           "recommencer avec confirmer=true."}
    resume = fiche(nom, objet)
    fichier = _fichiers_a_effacer(objet)
    remarque = None
    with transaction.atomic():
        objet.delete()
        if definition.apres_suppression:
            remarque = definition.apres_suppression(objet)
    if fichier:
        fichier.storage.delete(fichier.name)
    return {"supprime": True, "fiche": resume, "supprime_aussi": consequences, "remarque": remarque}
