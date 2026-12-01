"""
Vues refactorisées pour la génération de documents PDF.
Version optimisée utilisant PDFGenerator et templates Django.
"""
import logging
import re
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation

from django.http import HttpResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.db import transaction
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

from . import documents
from .models import Bail
from .pdf_generator import PDFGenerator
from .calculators import BailCalculator
from .exceptions import TarificationNotFoundError, InvalidPeriodError

# Configuration logging
logger = logging.getLogger(__name__)

# ============================================================================
# HELPERS
# ============================================================================

def _nom_fichier_sur(valeur, defaut="document"):
    """Ne garde que des caracteres surs pour un nom de fichier telecharge."""
    nettoye = re.sub(r'[^A-Za-z0-9._-]', '_', str(valeur))[:60]
    return nettoye or defaut


def _lire_date(valeur):
    """Date 'AAAA-MM-JJ' saisie dans un formulaire, ou None si absente/invalide."""
    try:
        return datetime.strptime(valeur or '', '%Y-%m-%d').date()
    except ValueError:
        return None


def _lire_decimal(valeur):
    """Nombre saisi (virgule ou point), ou None si absent/invalide."""
    try:
        nombre = Decimal(str(valeur).strip().replace(',', '.'))
    except (InvalidOperation, AttributeError):
        return None
    return nombre if nombre.is_finite() else None


# Traduction des mois en français
MOIS_FR = {
    1: 'Janvier', 2: 'Février', 3: 'Mars', 4: 'Avril',
    5: 'Mai', 6: 'Juin', 7: 'Juillet', 8: 'Août',
    9: 'Septembre', 10: 'Octobre', 11: 'Novembre', 12: 'Décembre'
}


def generer_periodes_disponibles(bail, nb_periodes=None):
    """
    Génère la liste des périodes disponibles pour un bail.

    Génère toutes les périodes depuis la date de début du bail jusqu'à aujourd'hui,
    permettant de générer des documents pour des tarifications terminées.
    Les périodes sont triées du plus récent au plus ancien.

    Args:
        bail: Instance de Bail
        nb_periodes: Ignoré (conservé pour compatibilité). Toutes les périodes
                     depuis le début du bail sont générées.

    Returns:
        list: Liste de dict {label, value}
    """
    periodes = []
    today = timezone.localdate()

    # Déterminer la date de début : date du bail ou première tarification
    date_debut_bail = bail.date_debut
    if not date_debut_bail:
        # Fallback : première tarification
        premiere_tarif = bail.tarifications.order_by('date_debut').first()
        if premiere_tarif:
            date_debut_bail = premiere_tarif.date_debut
        else:
            # Aucune tarification : générer 24 mois par défaut
            date_debut_bail = date(today.year - 2, today.month, 1)

    # Commencer au 1er du mois de début du bail
    current = date(date_debut_bail.year, date_debut_bail.month, 1)

    # Date limite : mois actuel, sans depasser la sortie du locataire
    date_limite = date(today.year, today.month, 1)
    if bail.date_fin:
        date_limite = min(date_limite, bail.date_fin)

    if bail.frequence_paiement == 'TRIMESTRIEL':
        # Trimestres : générer depuis le début du bail jusqu'à aujourd'hui
        while current <= date_limite:
            label = f"{MOIS_FR[current.month]} {current.year} - Trimestre"
            periodes.append({
                'label': label,
                'value': current.strftime('%Y-%m-%d')
            })

            # Avancer de 3 mois
            month = current.month + 3
            year = current.year
            while month > 12:
                month -= 12
                year += 1
            current = date(year, month, 1)
    else:
        # Mensuels : générer depuis le début du bail jusqu'à aujourd'hui
        while current <= date_limite:
            label = f"{MOIS_FR[current.month]} {current.year}"
            periodes.append({
                'label': label,
                'value': current.strftime('%Y-%m-%d')
            })

            # Mois suivant
            month = current.month + 1
            year = current.year
            if month > 12:
                month = 1
                year += 1
            current = date(year, month, 1)

    return list(reversed(periodes))  # Du plus récent au plus ancien


# ============================================================================
# VUES PDF (Refactorisées)
# ============================================================================

def _produire_et_conserver(params, enregistrer_regularisation=False):
    """Fabrique le PDF décrit par params et en garde une copie dans « Documents générés »."""
    document = documents.produire_document(params, enregistrer_regularisation=enregistrer_regularisation)
    documents.conserver(params, document, source='APPLICATION')
    return document['pdf']


@login_required
def generer_quittance_pdf(request, pk):
    """
    Génère une quittance de loyer pour un bail.
    Version refactorisée utilisant PDFGenerator et templates Django.
    """
    bail = get_object_or_404(Bail, pk=pk)

    logger.info(f"Demande quittance pour bail {pk} par user {request.user}")

    # GET : Afficher formulaire
    if request.method != 'POST':
        # Préparer contexte
        locataire = bail.occupants.filter(role='LOCATAIRE').first()
        tarif_actuel = bail.tarification_actuelle

        context = {
            'bail': bail,
            'locataire': locataire or "Non renseigné",
            'loyer_hc': tarif_actuel.loyer_hc if tarif_actuel else 0,
            'charges': tarif_actuel.charges if tarif_actuel else 0,
            'total': bail.loyer_ttc,
            'frequence': bail.get_frequence_paiement_display(),
            'periodes_disponibles': generer_periodes_disponibles(bail),
            'type_document': 'quittance',
        }

        return render(request, 'pdf_forms/quittance_form.html', context)

    # POST : Générer PDF
    try:
        periodes_selectionnees = request.POST.getlist('periodes')

        if not periodes_selectionnees:
            return HttpResponse("Erreur: Aucune période sélectionnée.", status=400)

        # Générer le PDF et en garder une copie (onglet Documents du bail)
        params = {'type': 'quittance', 'bail_id': bail.pk,
                  'mois': [p[:7] for p in periodes_selectionnees]}
        pdf_content = _produire_et_conserver(params)

        # Préparer nom fichier
        occupant = bail.occupants.filter(role='LOCATAIRE').first()
        nom_locataire = occupant.nom.upper().replace(" ", "_") if occupant else "Inconnu"

        date_debut = _nom_fichier_sur(min(periodes_selectionnees), "debut")
        date_fin = _nom_fichier_sur(max(periodes_selectionnees), "fin")
        periode_str = f"{date_debut}_{date_fin}" if date_debut != date_fin else date_debut

        filename = f"Quittance_{_nom_fichier_sur(nom_locataire)}_{periode_str}.pdf"

        # Retourner PDF
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        logger.info(f"Quittance générée: {filename} ({len(pdf_content)} bytes)")
        return response

    except (TarificationNotFoundError, InvalidPeriodError, documents.ErreurDocument) as e:
        logger.error(f"Erreur génération quittance bail {pk}: {str(e)}")
        return HttpResponse(str(e), status=400)
    except ValueError:
        return HttpResponse("Erreur: période invalide.", status=400)
    except Exception:
        logger.exception(f"Erreur inattendue génération quittance bail {pk}")
        return HttpResponse("Une erreur interne est survenue. Consultez les logs pour plus de détails.", status=500)


@login_required
def generer_avis_echeance_pdf(request, pk):
    """
    Génère un avis d'échéance pour un bail.
    Version refactorisée utilisant PDFGenerator.
    """
    bail = get_object_or_404(Bail, pk=pk)

    logger.info(f"Demande avis d'échéance pour bail {pk}")

    # GET : Formulaire (réutilise le même template que quittance)
    if request.method != 'POST':
        locataire = bail.occupants.filter(role='LOCATAIRE').first()
        tarif_actuel = bail.tarification_actuelle

        context = {
            'bail': bail,
            'locataire': locataire or "Non renseigné",
            'loyer_hc': tarif_actuel.loyer_hc if tarif_actuel else 0,
            'charges': tarif_actuel.charges if tarif_actuel else 0,
            'total': bail.loyer_ttc,
            'frequence': bail.get_frequence_paiement_display(),
            'periodes_disponibles': generer_periodes_disponibles(bail, nb_periodes=12),
            'type_document': 'avis_echeance',
        }

        return render(request, 'pdf_forms/quittance_form.html', context)

    # POST : Générer PDF
    try:
        periodes_selectionnees = request.POST.getlist('periodes')

        if not periodes_selectionnees:
            return HttpResponse("Erreur: Aucune période sélectionnée.", status=400)

        params = {'type': 'avis_echeance', 'bail_id': bail.pk,
                  'mois': [p[:7] for p in periodes_selectionnees]}
        pdf_content = _produire_et_conserver(params)

        occupant = bail.occupants.filter(role='LOCATAIRE').first()
        nom_locataire = occupant.nom.upper().replace(" ", "_") if occupant else "Inconnu"

        date_debut = _nom_fichier_sur(min(periodes_selectionnees), "debut")
        filename = f"AvisEcheance_{_nom_fichier_sur(nom_locataire)}_{date_debut}.pdf"

        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        logger.info(f"Avis d'échéance généré: {filename}")
        return response

    except (TarificationNotFoundError, InvalidPeriodError, documents.ErreurDocument) as e:
        logger.error(f"Erreur génération avis bail {pk}: {str(e)}")
        return HttpResponse(str(e), status=400)
    except ValueError:
        return HttpResponse("Erreur: période invalide.", status=400)
    except Exception:
        logger.exception(f"Erreur génération avis bail {pk}")
        return HttpResponse("Une erreur interne est survenue. Consultez les logs pour plus de détails.", status=500)


# ============================================================================
# VUES PDF REFACTORISÉES - RÉGULARISATION
# ============================================================================

@login_required
def generer_regularisation_pdf(request, pk):
    """
    Génère le décompte de régularisation de charges sur une période donnée.
    Version refactorisée utilisant PDFGenerator et templates Django.
    """
    bail = get_object_or_404(Bail, pk=pk)

    logger.info(f"Demande régularisation pour bail {pk}")

    # GET : Afficher formulaire
    if request.method != 'POST':
        # Par défaut : Année précédente
        annee_prec = timezone.localdate().year - 1
        default_start = f"{annee_prec}-01-01"
        default_end = f"{annee_prec}-12-31"

        locataire = bail.occupants.filter(role='LOCATAIRE').first()

        context = {
            'bail': bail,
            'locataire': locataire or "Non renseigné",
            'default_start': default_start,
            'default_end': default_end,
        }

        return render(request, 'pdf_forms/regularisation_form.html', context)

    # POST : Générer PDF
    try:
        date_debut = request.POST.get('date_debut')
        date_fin = request.POST.get('date_fin')
        enregistrer = request.POST.get('enregistrer_historique') == 'on'

        if not date_debut or not date_fin:
            return HttpResponse("Erreur: Dates manquantes.", status=400)

        # Générer le PDF et en garder une copie (onglet Documents du bail)
        params = {'type': 'regularisation', 'bail_id': bail.pk, 'date_debut': date_debut,
                  'date_fin': date_fin, 'enregistrer_regularisation': enregistrer}
        pdf_content = _produire_et_conserver(params, enregistrer)

        # Préparer nom fichier
        filename = (
            f"Regularisation_{_nom_fichier_sur(date_debut)}"
            f"_{_nom_fichier_sur(date_fin)}.pdf"
        )

        # Retourner PDF
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        logger.info(f"Régularisation générée: {filename} ({len(pdf_content)} bytes)")
        return response

    except (TarificationNotFoundError, documents.ErreurDocument) as e:
        logger.error(f"Erreur génération régularisation bail {pk}: {str(e)}")
        return HttpResponse(str(e), status=400)
    except ValueError:
        return HttpResponse("Erreur: dates invalides.", status=400)
    except Exception:
        logger.exception(f"Erreur inattendue génération régularisation bail {pk}")
        return HttpResponse("Une erreur interne est survenue. Consultez les logs pour plus de détails.", status=500)


# ============================================================================
# VUES PDF REFACTORISÉES - SOLDE DE TOUT COMPTE
# ============================================================================

@login_required
def generer_solde_tout_compte_pdf(request, pk):
    """
    Génère l'arrêté de compte de fin de bail (Solde de tout compte).
    Version refactorisée utilisant PDFGenerator.
    """
    bail = get_object_or_404(Bail, pk=pk)

    logger.info(f"Demande solde tout compte pour bail {pk}")

    # GET : Afficher formulaire
    if request.method != 'POST':
        default_date = (bail.date_fin or timezone.localdate()).strftime('%Y-%m-%d')
        locataire = bail.occupants.filter(role='LOCATAIRE').first()

        context = {
            'bail': bail,
            'locataire': locataire or "Non renseigné",
            'depot_garantie': f"{bail.depot_garantie} €",
            'default_date': default_date,
        }

        return render(request, 'pdf_forms/solde_tout_compte_form.html', context)

    # POST : Générer PDF
    try:
        date_sortie = request.POST.get('date_sortie')
        statut_loyer = request.POST.get('statut_loyer')
        try:
            montant_retenues = Decimal(request.POST.get('montant_retenues') or 0)
        except (InvalidOperation, TypeError):
            return HttpResponse("Erreur: Montant des retenues invalide.", status=400)
        desc_retenues = request.POST.get('desc_retenues', '')

        if not date_sortie:
            return HttpResponse("Erreur: Date de sortie manquante.", status=400)

        # Générer le PDF et en garder une copie (onglet Documents du bail)
        params = {'type': 'solde_tout_compte', 'bail_id': bail.pk, 'date_sortie': date_sortie,
                  'statut_loyer': statut_loyer or '', 'montant_retenues': str(montant_retenues),
                  'desc_retenues': desc_retenues}
        pdf_content = _produire_et_conserver(params)

        # Nom du fichier
        filename = f"Solde_Tout_Compte_{bail.local.numero_porte}.pdf"

        # Retourner PDF
        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        logger.info(f"Solde tout compte généré: {filename}")
        return response

    except (TarificationNotFoundError, documents.ErreurDocument) as e:
        logger.error(f"Erreur génération solde bail {pk}: {str(e)}")
        return HttpResponse(str(e), status=400)
    except ValueError:
        return HttpResponse("Erreur: date de sortie invalide.", status=400)
    except Exception:
        logger.exception(f"Erreur génération solde bail {pk}")
        return HttpResponse("Une erreur interne est survenue. Consultez les logs pour plus de détails.", status=500)


# ============================================================================
# VUES PDF REFACTORISÉES - RÉVISION LOYER
# ============================================================================

def fetch_insee_indices(url, limit=8, max_retries=2):
    """Récupère les derniers indices (Trimestre, Valeur) sur le site de l'INSEE.

    Le résultat est mis en cache 24 h : les indices ne changent qu'une fois par
    trimestre, et l'appel réseau bloque un worker gunicorn le temps de la réponse.
    """
    import urllib.request
    import urllib.error
    import re
    import time

    cle_cache = f"insee-indices:{url}"
    en_cache = cache.get(cle_cache)
    if en_cache is not None:
        logger.debug("Indices INSEE servis depuis le cache")
        return en_cache

    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(
                url,
                data=None,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
                }
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                html = response.read().decode('utf-8')
                pattern = r'<th[^>]*>(T[1-4] [0-9]{4})</th>[\s\S]*?<td class="nombre">([0-9]+,[0-9]+)</td>'
                matches = re.findall(pattern, html)

                indices = []
                for match in matches[:limit]:
                    trimestre = match[0]
                    valeur = match[1].replace(',', '.')
                    indices.append({'trimestre': trimestre, 'valeur': float(valeur)})

                if not indices:
                    # Le format de la page a change : mieux vaut le savoir que
                    # de servir une liste vide sans explication.
                    logger.error(
                        "Aucun indice extrait de %s : le format de la page INSEE a "
                        "probablement change.", url,
                    )
                else:
                    cache.set(cle_cache, indices, 24 * 3600)
                return indices
        except urllib.error.URLError as e:
            wait_time = 2 ** attempt
            logger.warning(f"Erreur réseau INSEE (tentative {attempt + 1}/{max_retries}): {e}")
            if attempt < max_retries - 1:
                time.sleep(wait_time)
        except Exception as e:
            logger.warning(f"Erreur récupération INSEE : {e}")
            break

    return []


@login_required
def generer_revision_loyer_pdf(request, pk):
    """
    Génère le courrier de révision de loyer et redirige vers assistant si update_bail.
    Version refactorisée utilisant PDFGenerator.
    """
    bail = get_object_or_404(Bail, pk=pk)

    logger.info(f"Demande révision loyer pour bail {pk}")

    # GET : Afficher formulaire
    if request.method != 'POST':
        # Tentative de récupération des indices INSEE
        url_insee = "https://www.insee.fr/fr/statistiques/serie/001515333"  # IRL
        nom_indice = "IRL"
        if bail.local.type_local != 'APPART':
            url_insee = "https://www.insee.fr/fr/statistiques/serie/001515332"  # ILC
            nom_indice = "ILC"

        indices_dispos = fetch_insee_indices(url_insee)

        tarif_actuel = bail.tarification_actuelle
        loyer_actuel = f"{tarif_actuel.loyer_hc} €" if tarif_actuel else "Non défini"
        indice_actuel = tarif_actuel.indice_reference if tarif_actuel else None
        trimestre_actuel = tarif_actuel.trimestre_reference if tarif_actuel else None

        context = {
            'bail': bail,
            'nom_indice': nom_indice,
            'loyer_actuel': loyer_actuel,
            'indice_actuel': indice_actuel,
            'trimestre_actuel': trimestre_actuel,
            'indices_dispos': indices_dispos,
            'date_today': timezone.localdate().strftime('%Y-%m-%d'),
        }

        return render(request, 'pdf_forms/revision_loyer_form.html', context)

    # POST : Calculs
    choix = request.POST.get('choix_indice')
    if choix and choix != "MANUEL":
        val_str, _, nouveau_trimestre = choix.partition('|')
        nouvel_indice = _lire_decimal(val_str)
    else:
        if not request.POST.get('nouvel_indice_manuel'):
            return HttpResponse("Erreur: Nouvel indice non renseigné.", status=400)
        nouvel_indice = _lire_decimal(request.POST.get('nouvel_indice_manuel'))
        nouveau_trimestre = request.POST.get('nouveau_trimestre_manuel', '')
    if nouvel_indice is None or nouvel_indice <= 0:
        return HttpResponse("Erreur: Valeur d'indice invalide.", status=400)

    date_app = _lire_date(request.POST.get('date_application'))
    if not date_app:
        return HttpResponse("Erreur: Date d'application manquante ou invalide.", status=400)
    update_bail = request.POST.get('update_bail') == 'on'

    # Le calcul part du loyer en vigueur la veille de la date d'application.
    try:
        revision = BailCalculator.calculer_revision_irl(bail, nouvel_indice, date_application=date_app)
    except ValueError as e:
        return HttpResponse(f"Erreur : {e}", status=400)
    tarif_reference = revision['tarif_reference']

    try:
        # Si update_bail : rediriger vers l'assistant de creation de tarification.
        # La session ne stocke que du texte : les montants y sont mis en str.
        if update_bail:
            request.session['nouvelle_tarification'] = {
                'bail_id': bail.id,
                'date_application': date_app.strftime('%Y-%m-%d'),
                'nouveau_loyer_hc': str(revision['nouveau_loyer']),
                'charges': str(tarif_reference.charges),
                'taxes': str(tarif_reference.taxes),
                'nouvel_indice': str(revision['nouvel_indice']),
                'nouveau_trimestre': nouveau_trimestre,
                'ancien_loyer': str(revision['ancien_loyer']),
                'ancien_indice': str(revision['ancien_indice']),
                'reason': f"Révision {tarif_reference.trimestre_reference or 'loyer'} -> {nouveau_trimestre}"
            }

            return redirect('creer_tarification_from_revision', pk=bail.pk)

        # Sinon : générer juste le PDF (et en garder une copie)
        params = {'type': 'revision_loyer', 'bail_id': bail.pk, 'nouvel_indice': str(nouvel_indice),
                  'trimestre': nouveau_trimestre, 'date_application': date_app.isoformat()}
        pdf_content = _produire_et_conserver(params)

        filename = f"Revision_Loyer_{_nom_fichier_sur(bail.local.numero_porte)}.pdf"

        response = HttpResponse(pdf_content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        logger.info(f"Révision loyer générée: {filename}")
        return response

    except documents.ErreurDocument as e:
        return HttpResponse(f"Erreur : {e}", status=400)
    except Exception:
        logger.exception(f"Erreur génération révision bail {pk}")
        return HttpResponse("Une erreur interne est survenue. Consultez les logs pour plus de détails.", status=500)


# ============================================================================
# ASSISTANT CRÉATION TARIFICATION (après révision)
# ============================================================================

@login_required
def creer_tarification_from_revision(request, pk):
    """
    Assistant de création de tarification suite à une révision IRL/ILC.
    Affiche un formulaire pré-rempli pour validation manuelle.
    """
    from .models import BailTarification

    bail = get_object_or_404(Bail, pk=pk)
    data = request.session.get('nouvelle_tarification', {})

    if not data or data.get('bail_id') != bail.id:
        return HttpResponse("Erreur: Aucune révision en cours pour ce bail.", status=400)

    date_application = _lire_date(data.get('date_application'))
    context = {
        'bail': bail,
        'data': data,
        'date_fin_auto': (
            (date_application - timedelta(days=1)).strftime('%Y-%m-%d') if date_application else ""
        ),
    }

    if request.method != 'POST':
        return render(request, 'pdf_forms/tarification_revision_form.html', context)

    def refuser(message):
        """Reaffiche le formulaire avec le message, sans rien enregistrer."""
        context['erreur'] = message
        return render(request, 'pdf_forms/tarification_revision_form.html', context, status=400)

    # 1. Lecture et controle de la saisie
    date_fin_ancienne = _lire_date(request.POST.get('date_fin_ancienne'))
    date_debut = _lire_date(request.POST.get('date_debut'))
    if not date_fin_ancienne or not date_debut:
        return refuser("Les deux dates sont obligatoires (format JJ/MM/AAAA).")
    if date_fin_ancienne >= date_debut:
        return refuser(
            "L'ancienne tarification doit se terminer avant le début de la nouvelle "
            "(normalement la veille)."
        )

    montants = {}
    for champ, libelle in (('loyer_hc', 'Loyer HC'), ('charges', 'Charges'),
                           ('taxes', 'Taxes'), ('indice_reference', 'Indice de référence')):
        valeur = _lire_decimal(request.POST.get(champ))
        if valeur is None or valeur < 0:
            return refuser(f"Le champ « {libelle} » est vide ou invalide.")
        montants[champ] = valeur
    if montants['indice_reference'] <= 0:
        return refuser("L'indice de référence doit être strictement positif.")
    trimestre = request.POST.get('trimestre_reference', '').strip()

    # 2. Enregistrement (atomique : tout ou rien)
    try:
        with transaction.atomic():
            # La tarification a fermer est celle qui n'a pas encore de date de fin.
            tarif_ouvert = bail.tarifications.filter(date_fin__isnull=True).first()
            if tarif_ouvert:
                tarif_ouvert.date_fin = date_fin_ancienne
                tarif_ouvert.save()
                logger.info(f"Tarification {tarif_ouvert.pk} fermée au {date_fin_ancienne}")

            nouvelle_tarif = BailTarification.objects.create(
                bail=bail,
                date_debut=date_debut,
                date_fin=None,
                loyer_hc=montants['loyer_hc'],
                charges=montants['charges'],
                taxes=montants['taxes'],
                indice_reference=montants['indice_reference'],
                trimestre_reference=trimestre,
                reason=request.POST.get('reason', '').strip(),
                notes=(
                    f"Révision IRL/ILC. Ancien loyer : {data.get('ancien_loyer')} €, "
                    f"nouvel indice : {montants['indice_reference']}"
                ),
            )
            logger.info(f"Nouvelle tarification {nouvelle_tarif.pk} créée pour bail {bail.pk}")
    except ValidationError as e:
        # Chevauchement, date avant le debut du bail... : message lisible.
        return refuser(" ".join(e.messages))

    # Le bail garde en memoire ses anciennes tarifications : on l'actualise
    # avant de generer le courrier.
    bail.vider_cache_tarifications()

    # 3. Générer le courrier PDF (le calcul repart du loyer d'avant la revision)
    try:
        generator = PDFGenerator(bail)
        pdf_content = generator.generer_revision_loyer(
            montants['indice_reference'], trimestre, date_debut,
            _lire_decimal(data.get('ancien_indice')),
        )
    except ValueError as e:
        return HttpResponse(
            f"La tarification a bien été créée, mais le courrier n'a pas pu être généré : {e}",
            status=400,
        )
    except Exception:
        logger.exception(f"Erreur génération courrier révision bail {pk}")
        return HttpResponse(
            "La tarification a bien été créée, mais le courrier n'a pas pu être généré. "
            "Consultez les logs pour plus de détails.",
            status=500,
        )

    # Nettoyer la session
    request.session.pop('nouvelle_tarification', None)

    filename = f"Revision_Loyer_{_nom_fichier_sur(bail.local.numero_porte)}.pdf"
    response = HttpResponse(pdf_content, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
