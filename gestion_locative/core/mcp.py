"""
Serveur MCP (Model Context Protocol) de l'appli, à l'adresse /mcp.

Claude (web, ordinateur, téléphone, Claude Code) y envoie des messages
JSON-RPC en HTTP POST (transport « Streamable HTTP »). Ce serveur est sans
session et répond toujours en JSON simple, ce que la spécification autorise :
pas de flux SSE, donc rien de particulier à régler sur le proxy du NAS.

Chaque requête doit porter un jeton obtenu par la connexion OAuth (oauth.py) :
les outils agissent alors au nom de la personne qui a autorisé Claude.
"""
import json
import logging
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.http.request import validate_host
from django.views.decorators.csrf import csrf_exempt

from . import mcp_outils, oauth

journal = logging.getLogger(__name__)

# Versions du protocole comprises, de la plus récente à la plus ancienne.
VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"]

INSTRUCTIONS = (
    "Application « Gestion locative » : immeubles, locaux, baux, locataires, loyers (tarifications "
    "successives), dépenses et charges, crédits, fiscalité, et documents (quittances, avis d'échéance, "
    "régularisations de charges, courriers de révision de loyer). "
    "Commencer par lire_patrimoine (vue d'ensemble, avec les identifiants), puis lire_immeuble ou lire_bail. "
    "lister_alertes signale ce qui demande une action (tarification manquante, révision de loyer possible, "
    "locataire sans e-mail, bien sans dossier d'archives). "
    "Dates au format AAAA-MM-JJ, mois au format AAAA-MM, montants en euros. "
    "preparer_document calcule un document et renvoie ses montants et un lien de téléchargement "
    "(la personne doit être connectée à l'application pour l'ouvrir) ; avec archiver=true, le PDF est aussi "
    "enregistré dans le dossier d'archives du bien. "
    "Archives du NAS : explorer_archives parcourt les dossiers (lecture seule). L'écriture n'est permise que "
    "dans le dossier d'archives choisi pour chaque bien (definir_dossier_archives), sans jamais modifier ni "
    "supprimer un fichier existant : choisir ce dossier AVEC la personne, ne jamais le deviner. "
    "Factures : la personne les photographie dans la page Factures de l'application ; « traite mes "
    "factures » = lister_pieces_a_traiter, lire_piece pour chacune, puis classer_facture (dépense à "
    "répartir et/ou charge déductible, justificatif, copie dans le dossier d'archives du bien, mémoire du "
    "fournisseur). Demander l'accord pour un fournisseur nouveau ou un classement incertain. "
    "Relevé bancaire (même page, PDF ou CSV) : lire_piece, operations_attendues sur la période du relevé, "
    "comparer, faire le point avec la personne, puis classer_document. "
    "E-mails : l'application envoie elle-même les quittances automatiques (case du bail, "
    "regler_quittance_automatique) et un récapitulatif hebdomadaire des alertes ; envoyer_quittance "
    "envoie une quittance au locataire après accord explicite ; lister_envois montre le journal. "
    "Comptable : « prépare le point TVA du trimestre » = preparer_point_comptable (ZIP des justificatifs à "
    "déposer sur le portail du cabinet + brouillon d'e-mail à créer dans Gmail, jamais envoyé par Claude), "
    "puis noter_point_comptable quand la personne l'a envoyé. "
    "Chrome du NAS (autre connecteur, la personne s'est connectée elle-même aux sites) : fichiers "
    "téléchargés → lister_telechargements_chrome puis importer_telechargements_chrome ; dépôt chez le "
    "comptable → preparer_depot_comptable puis browser_file_upload avec les chemins donnés ; ne jamais "
    "valider un paiement ni un envoi à la place de la personne. "
    "Toutes les autres fiches (clés de répartition et quote-parts, locaux, baux, tarifications, occupants, "
    "crédits, dépenses...) : decrire_donnees pour connaître les champs, lister_objets, enregistrer_objet "
    "(créer ou modifier), supprimer_objet (en deux temps, avec l'accord de la personne). "
    "Annoncer clairement chaque document produit et chaque modification faite."
)


def _origine_autorisee(origine, request):
    """Protection contre le « DNS rebinding » demandée par la spécification :
    un navigateur ne doit pas pouvoir appeler /mcp depuis un autre site."""
    hote = urlsplit(origine).hostname or ""
    return validate_host(hote, settings.ALLOWED_HOSTS) or hote == request.get_host().split(":")[0]


def _erreur(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _initialiser(params):
    demandee = params.get("protocolVersion")
    return {
        "protocolVersion": demandee if demandee in VERSIONS else VERSIONS[0],
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "gestion-locative", "title": "Gestion locative", "version": settings.BUILD_VERSION[:12]},
        "instructions": INSTRUCTIONS,
    }


def _traiter(message, utilisateur, url_base=""):
    """Un message JSON-RPC → la réponse (dict), ou None pour une notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _erreur(None, -32600, "Requête JSON-RPC invalide.")
    methode, id_ = message.get("method"), message.get("id")
    if not isinstance(methode, str) or "id" not in message:
        return None  # notification (ex. notifications/initialized) ou réponse du client : rien à renvoyer
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _erreur(id_, -32602, "« params » doit être un objet.")
    try:
        if methode == "initialize":
            resultat = _initialiser(params)
        elif methode == "ping":
            resultat = {}
        elif methode == "tools/list":
            resultat = {"tools": mcp_outils.definitions()}
        elif methode == "tools/call":
            resultat = mcp_outils.appeler(params.get("name"), params.get("arguments") or {}, utilisateur, url_base)
        else:
            return _erreur(id_, -32601, f"Méthode non prise en charge : {methode}")
    except mcp_outils.OutilInconnu as e:
        return _erreur(id_, -32602, f"Outil inconnu : {e}")
    except Exception:
        journal.exception("Erreur MCP (%s)", methode)
        return _erreur(id_, -32603, "Erreur interne de l'application.")
    return {"jsonrpc": "2.0", "id": id_, "result": resultat}


@csrf_exempt
def point_mcp(request):
    origine = request.headers.get("Origin")
    if origine and not _origine_autorisee(origine, request):
        return HttpResponse("Origine refusée", status=403, content_type="text/plain")

    utilisateur, jeton_fourni = oauth.utilisateur_du_jeton(request)
    if not utilisateur:
        return oauth.refus(request, jeton_fourni)

    if request.method != "POST":
        # Pas de flux d'événements (GET) ni de session à fermer (DELETE) : permis par la spécification.
        reponse = HttpResponse(status=405)
        reponse["Allow"] = "POST"
        return reponse

    try:
        message = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(_erreur(None, -32700, "JSON illisible."), status=400)

    if isinstance(message, list):  # lot de messages (version 2025-03-26)
        base = oauth.url_base(request)
        reponses = [r for r in (_traiter(m, utilisateur, base) for m in message) if r]
        return JsonResponse(reponses, safe=False) if reponses else HttpResponse(status=202)
    reponse = _traiter(message, utilisateur, oauth.url_base(request))
    return JsonResponse(reponse) if reponse else HttpResponse(status=202)
