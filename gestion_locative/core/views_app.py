import hashlib
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordChangeView
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.db import transaction
from django.shortcuts import render, redirect, get_object_or_404, resolve_url
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from django import forms as django_forms
from django.http import HttpResponse, Http404

from core.models import (
    Proprietaire, Immeuble, Local, Bail, BailTarification, Occupant,
    Regularisation, EstimationValeur, CreditImmobilier, EcheanceCredit,
    CleRepartition, QuotePart, Depense, Consommation, Ajustement,
    ChargeFiscale, Amortissement, VacanceLocative, DocumentGenere, ReleveCopropriete,
    RecalageCredit, InteretsReelsCredit,
)
from core.forms import (
    DepenseQuickForm, ImmeubleForm, LocalForm, BailForm,
    BailTarificationForm, OccupantForm, EstimationValeurForm,
    CreditImmobilierForm, DepenseForm, CleRepartitionForm,
    QuotePartForm, ConsommationForm, RegularisationForm, AjustementForm,
    ProprietaireForm, ChargeFiscaleForm, AmortissementForm, VacanceLocativeForm,
    MotDePasseForm,
    ReleveCoproprieteForm, RecalageCreditForm, InteretsReelsCreditForm,
)
from core import charges as charges_immeuble
from core.calculators import BailCalculator
from core.patrimoine_calculators import (
    PatrimoineCalculator, RentabiliteCalculator, RatiosCalculator,
    FiscaliteCalculator, CreditGenerator, ErreurEcheancier,
)

from core.views import generer_periodes_disponibles

logger = logging.getLogger(__name__)

# Hypothese de revalorisation du patrimoine utilisee par la projection a 10 ans.
# Affichee telle quelle sur le graphique : ce n'est pas une donnee mesuree.
TAUX_REVALORISATION_ANNUEL = Decimal('1.02')


# Onglets existants : toute autre valeur dans l'adresse renvoie une page 404
# (et non une erreur 500 « gabarit introuvable »).
ONGLETS_IMMEUBLE = ('general', 'locaux', 'charges', 'finances', 'consommations', 'estimations')
ONGLETS_BAIL = ('info', 'occupants', 'regularisations', 'documents')


def annee_demandee(request, defaut):
    """Annee lue dans ?annee=, ou la valeur par defaut si elle est absente ou illisible.

    Une adresse modifiee a la main (?annee=abc) ne doit pas provoquer une erreur 500.
    """
    try:
        annee = int(request.GET.get('annee', defaut))
    except (TypeError, ValueError):
        return defaut
    return annee if 1900 <= annee <= 2200 else defaut


def _onglet_actif(request, onglets, defaut):
    """Onglet demande par ?tab=, s'il existe."""
    onglet = request.GET.get('tab', defaut)
    return onglet if onglet in onglets else defaut


def _parent_fixe(form, nom_champ):
    """Le parent (immeuble, bail, local, cle) d'un objet vient de l'adresse de la page.

    Le champ est cache ET desactive : Django ignore alors la valeur envoyee par le
    navigateur et garde celle du serveur (initial a la creation, instance a la
    modification). Un champ cache modifie a la main ne peut donc pas rattacher
    l'objet a un autre parent.
    """
    champ = form.fields[nom_champ]
    champ.widget = django_forms.HiddenInput()
    champ.disabled = True


# Limitation des tentatives de connexion (M-04)
MAX_TENTATIVES_CONNEXION = 5
DUREE_BLOCAGE_SECONDES = 15 * 60


def _cle_tentatives(request, username):
    """Clé de comptage : combinaison de l'IP source et de l'identifiant visé.

    L'ensemble est haché : un identifiant saisi peut contenir n'importe quel
    caractère, y compris ceux qu'un backend de cache refuse.
    """
    ip = request.META.get('REMOTE_ADDR', 'inconnue')
    empreinte = hashlib.sha256(f"{ip}:{username}".encode('utf-8')).hexdigest()[:32]
    return f"login-echecs:{empreinte}"


def login_view(request):
    """Page de connexion custom."""
    if request.user.is_authenticated:
        return redirect('app_dashboard')

    error = None
    if request.method == 'POST':
        username = request.POST.get('username', '')
        password = request.POST.get('password', '')
        cle = _cle_tentatives(request, username)
        tentatives = cache.get(cle, 0)

        if tentatives >= MAX_TENTATIVES_CONNEXION:
            logger.warning("Connexion bloquee (trop de tentatives) pour %s", cle)
            error = (
                "Trop de tentatives echouees. Reessayez dans "
                f"{DUREE_BLOCAGE_SECONDES // 60} minutes."
            )
            return render(request, 'app/auth/login.html', {'error': error})

        user = authenticate(request, username=username, password=password)
        if user is not None:
            cache.delete(cle)
            login(request, user)
            return redirect(_url_de_redirection(request))

        cache.set(cle, tentatives + 1, DUREE_BLOCAGE_SECONDES)
        error = "Identifiants incorrects."

    return render(request, 'app/auth/login.html', {'error': error})


def _url_de_redirection(request):
    """Valide le parametre ?next= pour ne jamais rediriger hors du site (C-05)."""
    next_url = request.GET.get('next') or request.POST.get('next')
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return resolve_url('app_dashboard')


def logout_view(request):
    """Déconnexion (POST uniquement).

    Un simple lien (GET) pourrait etre declenche par une autre page a l'insu de
    l'utilisateur ; on exige donc un formulaire avec jeton CSRF.
    """
    if request.method != 'POST':
        return redirect('app_dashboard')
    logout(request)
    return redirect('app_login')


@login_required
def dashboard_view(request):
    """Dashboard portfolio : KPIs globaux + cartes immeubles."""
    immeubles = Immeuble.objects.select_related('proprietaire').prefetch_related(
        'locaux__baux__tarifications',
        'locaux__baux__occupants',
        'locaux__vacances',
        'credits',
        'estimations',
    ).order_by('nom')

    immeubles_data = []
    total_valeur = Decimal('0')
    total_crd = Decimal('0')
    total_cashflow = Decimal('0')
    annee = timezone.localdate().year

    for immeuble in immeubles:
        valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
        crd = PatrimoineCalculator.get_capital_restant_du(immeuble)
        valeur_nette = PatrimoineCalculator.get_valeur_nette(immeuble)
        rendement_brut = RentabiliteCalculator.get_rendement_brut(immeuble)
        rendement_net = RentabiliteCalculator.get_rendement_net(immeuble)
        cashflow = RentabiliteCalculator.get_cashflow_mensuel(immeuble)
        taux_occupation = RatiosCalculator.get_taux_occupation(immeuble, annee)

        total_valeur += valeur or Decimal('0')
        total_crd += crd or Decimal('0')
        total_cashflow += cashflow or Decimal('0')

        immeubles_data.append({
            'immeuble': immeuble,
            'valeur': valeur,
            'crd': crd,
            'valeur_nette': valeur_nette,
            'rendement_brut': rendement_brut,
            'rendement_net': rendement_net,
            'cashflow': cashflow,
            'taux_occupation': taux_occupation,
        })

    context = {
        'immeubles_data': immeubles_data,
        'total_valeur': total_valeur,
        'total_crd': total_crd,
        'total_valeur_nette': total_valeur - total_crd,
        'total_cashflow': total_cashflow,
    }

    return render(request, 'app/dashboard/index.html', context)


# ─── Dépenses ────────────────────────────────────────────────────────────────

@login_required
def depense_quick_add_view(request):
    """Formulaire rapide d'ajout de dépense (mobile-first)."""
    if request.method == 'POST':
        form = DepenseQuickForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                depense, charge = form.enregistrer()
            except ValidationError as erreur:
                form.add_error(None, erreur)
            else:
                if form.cleaned_data.get('justificatif'):
                    _archiver_justificatif(request, depense or charge, montant=form.cleaned_data['montant'])
                faits = []
                if depense:
                    faits.append(f"{depense.montant} € à répartir (clé {depense.cle_repartition.nom})")
                if charge:
                    faits.append(f"{charge.montant} € non récupérables ({charge.get_type_charge_display()})")
                messages.success(request, f'« {form.cleaned_data["libelle"]} » enregistrée : ' + " ; ".join(faits) + ".")
                return redirect('app_dashboard')
    else:
        form = DepenseQuickForm(initial={'date': timezone.localdate(), 'nature': 'REPARTIR'})

    return render(request, 'app/depenses/quick_add.html', {'form': form})


# ─── Immeubles ───────────────────────────────────────────────────────────────

@login_required
def immeuble_detail_view(request, pk):
    """Vue détaillée d'un immeuble avec onglets."""
    immeuble = get_object_or_404(
        Immeuble.objects.select_related('proprietaire').prefetch_related(
            'locaux__baux__tarifications',
            'locaux__baux__occupants',
            'locaux__vacances',
            'credits',
            'estimations',
            'charges_fiscales',
        ),
        pk=pk,
    )

    annee = timezone.localdate().year
    valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
    crd = PatrimoineCalculator.get_capital_restant_du(immeuble)

    context = {
        'immeuble': immeuble,
        'valeur': valeur,
        'crd': crd,
        'valeur_nette': PatrimoineCalculator.get_valeur_nette(immeuble),
        'plus_value': PatrimoineCalculator.get_plus_value_latente(immeuble),
        'rendement_brut': RentabiliteCalculator.get_rendement_brut(immeuble),
        'rendement_net': RentabiliteCalculator.get_rendement_net(immeuble),
        'cashflow': RentabiliteCalculator.get_cashflow_mensuel(immeuble),
        'taux_occupation': RatiosCalculator.get_taux_occupation(immeuble, annee),
        'active_tab': _onglet_actif(request, ONGLETS_IMMEUBLE, 'general'),
        # Filtres de l'onglet Charges (année, local), gardés dans l'adresse de la page
        'filtres_onglet': urlencode({cle: request.GET[cle] for cle in ('annee', 'local')
                                     if request.GET.get(cle, '').isdigit()}),
    }

    return render(request, 'app/immeubles/detail.html', context)


def _fiches_de_copropriete(immeuble):
    """Dépenses et charges créées par un relevé de copropriété : elles se modifient par le relevé."""
    liens = list(immeuble.releves_copropriete.values_list('depense_id', 'charge_id', 'charge_fonds_id'))
    return {
        'ids_depenses_copro': {d for d, _c, _f in liens if d},
        'ids_charges_copro': {pk for _d, c, f in liens for pk in (c, f) if pk},
    }


@login_required
def immeuble_tab_view(request, pk, tab):
    """Rendu partiel d'un onglet immeuble (HTMX)."""
    if tab not in ONGLETS_IMMEUBLE:
        raise Http404("Onglet inconnu")
    immeuble = get_object_or_404(
        Immeuble.objects.select_related('proprietaire').prefetch_related(
            'locaux__baux__tarifications',
            'locaux__baux__occupants',
            'locaux__vacances',
            'credits',
            'estimations',
            'charges_fiscales',
            'depenses__cle_repartition',
            'cles_repartition__quote_parts__local',
            'locaux__consommations__cle_repartition',
        ),
        pk=pk,
    )

    aujourd_hui = timezone.localdate()
    annee = aujourd_hui.year
    context = {
        'immeuble': immeuble,
        'valeur': PatrimoineCalculator.get_valeur_actuelle(immeuble),
        'crd': PatrimoineCalculator.get_capital_restant_du(immeuble),
        'valeur_nette': PatrimoineCalculator.get_valeur_nette(immeuble),
        'plus_value': PatrimoineCalculator.get_plus_value_latente(immeuble),
        'rendement_brut': RentabiliteCalculator.get_rendement_brut(immeuble),
        'rendement_net': RentabiliteCalculator.get_rendement_net(immeuble),
        'cashflow': RentabiliteCalculator.get_cashflow_mensuel(immeuble),
        'taux_occupation': RatiosCalculator.get_taux_occupation(immeuble, annee),
    }

    # Données spécifiques par onglet
    if tab == 'general':
        context['indicateurs'] = RatiosCalculator.get_indicateurs_immeuble(immeuble, aujourd_hui)
    elif tab == 'locaux':
        locaux_data = []
        for local in immeuble.locaux.all():
            # Meme definition du « bail en cours » que les calculs financiers.
            bail_actif = local.bail_en_cours(aujourd_hui)
            locataire = None
            if bail_actif:
                locataire = next(
                    (o for o in bail_actif.occupants.all() if o.role == 'LOCATAIRE'), None
                )
            # Local vacant : on garde un acces au bail a venir (pour preparer
            # l'entree) ou au dernier bail termine (solde de tout compte...).
            autre_bail, autre_bail_libelle = None, ''
            if not bail_actif:
                baux = sorted(local.baux.all(), key=lambda b: b.date_debut, reverse=True)
                if baux:
                    autre_bail = baux[0]
                    autre_bail_libelle = (
                        'Bail a venir' if autre_bail.date_debut > aujourd_hui else 'Dernier bail'
                    )
            locaux_data.append({
                'local': local,
                'bail_actif': bail_actif,
                'locataire': locataire,
                'autre_bail': autre_bail,
                'autre_bail_libelle': autre_bail_libelle,
            })
        context['locaux_data'] = locaux_data
        context['vacances'] = VacanceLocative.objects.filter(
            local__immeuble=immeuble,
        ).select_related('local').order_by('-date_debut')
        context['mois_courant'] = aujourd_hui.strftime('%Y-%m')
    elif tab == 'finances':
        context['credits'] = immeuble.credits.all()
        context['charges_fiscales'] = immeuble.charges_fiscales.order_by('-annee', 'type_charge')
        context['amortissements'] = [
            {
                'objet': amort,
                'dotation': amort.dotation_annuelle,
                'vnc': amort.get_valeur_nette_comptable(aujourd_hui),
            }
            for amort in immeuble.amortissements.order_by('date_mise_service')
        ]
        context['charges_annuelles'] = RentabiliteCalculator.get_charges_annuelles(immeuble, annee)
        context['interets_annuels'] = RentabiliteCalculator.get_interets_annuels(immeuble, annee)
        context.update(_fiches_de_copropriete(immeuble))
    elif tab == 'charges':
        from core import copropriete

        annees = charges_immeuble.annees_disponibles(immeuble, aujourd_hui)
        demandee = request.GET.get('annee', '')
        annee_choisie = int(demandee) if demandee.isdigit() and 1900 <= int(demandee) <= 2200 else annee
        if annee_choisie not in annees:
            annees = sorted(annees + [annee_choisie], reverse=True)
        local_id = request.GET.get('local', '')
        local_choisi = next((l for l in immeuble.locaux.all() if str(l.pk) == local_id), None)
        context.update(charges_immeuble.charges_de_l_annee(immeuble, annee_choisie, local_choisi))
        context.update({
            'annees': annees,
            'annee_choisie': annee_choisie,
            'local_choisi': local_choisi,
            'locaux': sorted(immeuble.locaux.all(), key=lambda l: (l.etage, l.numero_porte)),
            'cles': immeuble.cles_repartition.prefetch_related('quote_parts'),
            'adresse_onglet': '?' + urlencode({'tab': 'charges', 'annee': annee_choisie,
                                               **({'local': local_choisi.pk} if local_choisi else {})}),
            'copro': copropriete.resume(immeuble, annee_choisie),
            'aide_2044': (copropriete.aide_2044(immeuble, annee_choisie)
                          if immeuble.regime_fiscal == 'REVENUS_FONCIERS' else None),
        })
        context.update(_fiches_de_copropriete(immeuble))
    elif tab == 'consommations':
        from core import eau

        context['consommations'] = Consommation.objects.filter(
            local__immeuble=immeuble,
        ).select_related('local', 'cle_repartition').order_by('-date_releve')[:30]
        annees = charges_immeuble.annees_disponibles(immeuble, aujourd_hui)
        demandee = request.GET.get('annee', '')
        annee_choisie = int(demandee) if demandee.isdigit() and 1900 <= int(demandee) <= 2200 else annee
        if annee_choisie not in annees:
            annees = sorted(annees + [annee_choisie], reverse=True)
        context['annees'], context['annee_choisie'] = annees, annee_choisie
        context['adresse_onglet'] = f'?tab=consommations&annee={annee_choisie}'
        context['cles_eau'] = [
            {'cle': cle,
             'calcul': (eau.CalculEau(cle, date(annee_choisie, 1, 1), date(annee_choisie, 12, 31))
                        if eau.utilise_le_compteur_reel(cle) else None)}
            for cle in immeuble.cles_repartition.filter(mode_repartition='CONSOMMATION').select_related(
                'local_du_reste')
        ]

    template = f'app/immeubles/_tab_{tab}.html'
    return render(request, template, context)


# ─── Baux ────────────────────────────────────────────────────────────────────

@login_required
def bail_detail_view(request, pk):
    """Vue detaillee d'un bail avec onglets."""
    bail = get_object_or_404(
        Bail.objects.select_related('local__immeuble__proprietaire').prefetch_related(
            'tarifications',
            'occupants',
            'regularisations',
            'ajustements',
        ),
        pk=pk,
    )

    locataire = bail.occupants.filter(role='LOCATAIRE').first()
    tarif = bail.tarification_actuelle

    context = {
        'bail': bail,
        'locataire': locataire,
        'tarif': tarif,
        'active_tab': _onglet_actif(request, ONGLETS_BAIL, 'info'),
    }

    return render(request, 'app/baux/detail.html', context)


@login_required
def bail_tab_view(request, pk, tab):
    """Rendu partiel d'un onglet bail (HTMX)."""
    if tab not in ONGLETS_BAIL:
        raise Http404("Onglet inconnu")
    bail = get_object_or_404(
        Bail.objects.select_related('local__immeuble__proprietaire').prefetch_related(
            'tarifications',
            'occupants',
            'regularisations',
            'ajustements',
        ),
        pk=pk,
    )

    context = {'bail': bail}

    if tab == 'info':
        context['tarif'] = bail.tarification_actuelle
        context['tarifications'] = bail.tarifications.all()
        context['alertes_tarifs'] = BailCalculator.alertes_tarifications(bail)
        context['locataire'] = bail.occupants.filter(role='LOCATAIRE').first()
    elif tab == 'occupants':
        context['locataires'] = bail.occupants.filter(role='LOCATAIRE')
        context['garants'] = bail.occupants.filter(role='GARANT')
    elif tab == 'regularisations':
        context['regularisations'] = bail.regularisations.all()
        context['ajustements'] = bail.ajustements.all()
    elif tab == 'documents':
        context['periodes_disponibles'] = generer_periodes_disponibles(bail)
        context['documents_generes'] = bail.documents_generes.all()

    template = f'app/baux/_tab_{tab}.html'
    return render(request, template, context)


# ═══════════════════════════════════════════════════════════════════════════════
# CRUD - Vues modals HTMX
# ═══════════════════════════════════════════════════════════════════════════════

def _modal_form_response(request, form, title, action_url, submit_label='Enregistrer'):
    """Helper : rendu d'un formulaire dans la modal."""
    return render(request, 'app/_modal_form.html', {
        'form': form,
        'modal_title': title,
        'form_action': action_url,
        'submit_label': submit_label,
    })


def _modal_success(redirect_url=None):
    """Helper : reponse HTMX apres succes (ferme la modal + reload page)."""
    resp = HttpResponse(status=204)
    resp['HX-Trigger'] = 'closeModal'
    if redirect_url:
        resp['HX-Redirect'] = redirect_url
    else:
        resp['HX-Refresh'] = 'true'
    return resp


def _formulaire_modal(request, form_class, titre, action_url, *, instance=None,
                      parent=None, initial=None, form_kwargs=None, redirection=None, apres=None):
    """Affiche puis traite un formulaire de creation / modification dans la modale HTMX.

    Args:
        parent: tuple (nom_du_champ, objet) — le parent vient de l'adresse de la
            page et ne peut pas etre change depuis le formulaire (voir _parent_fixe).
        initial: valeurs pre-remplies a la creation.
        form_kwargs: arguments propres au formulaire (ex : immeuble=... pour
            limiter les listes deroulantes).
        redirection: fonction objet -> URL a ouvrir apres l'enregistrement
            (par defaut : rechargement de la page courante).
        apres: fonction objet -> None appelee juste apres l'enregistrement, dans
            la meme transaction (ex : recalculer l'echeancier d'un credit). Si elle
            leve ValidationError, rien n'est enregistre et le message s'affiche
            dans le formulaire.
    """
    initial = dict(initial or {})
    if parent and instance is None:
        initial[parent[0]] = parent[1]
    est_post = request.method == 'POST'
    form = form_class(
        request.POST if est_post else None,
        request.FILES if est_post else None,
        instance=instance, initial=initial, **(form_kwargs or {}),
    )
    if parent:
        _parent_fixe(form, parent[0])

    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                objet = form.save()
                if apres:
                    apres(objet)
        except ValidationError as erreur:
            form.add_error(None, erreur.messages)
        else:
            if 'justificatif' in form.changed_data:
                _archiver_justificatif(request, objet)
            return _modal_success(redirect_url=redirection(objet) if redirection else None)
    return _modal_form_response(request, form, titre, action_url)


def _archiver_justificatif(request, objet, montant=None):
    """Nouveau justificatif envoyé par un formulaire : copie dans les archives du
    bien (core/justificatifs.py). Un échec est signalé sans bloquer l'enregistrement."""
    from core import justificatifs

    if getattr(objet, 'justificatif', None):
        avertissement = justificatifs.archiver_sans_bloquer(objet, montant)
        if avertissement:
            messages.warning(request, avertissement)


def _suppression_modal(request, objet, action_url, redirection=None, avertissement=None,
                       avant_suppression=None, verification=None, apres_suppression=None):
    """Confirmation puis suppression d'un objet (modale HTMX).

    Args:
        avertissement: texte affiche dans la confirmation (ex : ce qui sera
            supprime en cascade avec l'objet).
        avant_suppression: fonction appelee juste avant la suppression
            (ex : effacer le fichier justificatif du disque).
        verification: fonction objet -> message (suppression impossible, rien
            n'est fait) ou None (suppression possible).
        apres_suppression: fonction appelee juste apres la suppression, dans la
            meme transaction (ex : recalculer l'echeancier d'un credit).
    """
    impossible = verification(objet) if verification else None
    if request.method == 'POST' and not impossible:
        with transaction.atomic():
            if avant_suppression:
                avant_suppression(objet)
            objet.delete()
            if apres_suppression:
                apres_suppression(objet)
        return _modal_success(redirect_url=redirection)
    return render(request, 'app/_modal_confirm_delete.html', {
        'object': objet,
        'delete_action': action_url,
        'avertissement': avertissement,
        'impossible': impossible,
    })


# ─── CRUD Immeuble ───────────────────────────────────────────────────────────

@login_required
def immeuble_create_view(request):
    """Creer un immeuble (modal HTMX)."""
    return _formulaire_modal(
        request, ImmeubleForm, 'Nouvel immeuble', '/app/immeubles/creer/',
        redirection=lambda immeuble: f'/app/immeubles/{immeuble.pk}/',
    )


@login_required
def immeuble_edit_view(request, pk):
    """Modifier un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=pk)
    return _formulaire_modal(
        request, ImmeubleForm, f'Modifier {immeuble.nom}', f'/app/immeubles/{pk}/modifier/',
        instance=immeuble,
    )


@login_required
def immeuble_delete_view(request, pk):
    """Supprimer un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=pk)
    return _suppression_modal(
        request, immeuble, f'/app/immeubles/{pk}/supprimer/', redirection='/app/',
        avertissement=(
            "Tout ce qui est rattaché à cet immeuble sera supprimé aussi : locaux, baux, "
            "tarifications, occupants, régularisations, crédits, dépenses, charges fiscales."
        ),
    )


# ─── CRUD Local ──────────────────────────────────────────────────────────────

@login_required
def local_create_view(request, immeuble_pk):
    """Creer un local pour un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, LocalForm, f'Nouveau local - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/locaux/creer/', parent=('immeuble', immeuble),
    )


@login_required
def local_edit_view(request, pk):
    """Modifier un local (modal HTMX)."""
    local = get_object_or_404(Local, pk=pk)
    return _formulaire_modal(
        request, LocalForm, f'Modifier local {local.numero_porte}', f'/app/locaux/{pk}/modifier/',
        instance=local, parent=('immeuble', local.immeuble),
    )


@login_required
def local_delete_view(request, pk):
    """Supprimer un local (modal HTMX)."""
    local = get_object_or_404(Local, pk=pk)
    return _suppression_modal(request, local, f'/app/locaux/{pk}/supprimer/')


# ─── CRUD Bail ───────────────────────────────────────────────────────────────

@login_required
def bail_create_view(request, local_pk):
    """Creer un bail pour un local (modal HTMX)."""
    local = get_object_or_404(Local, pk=local_pk)
    return _formulaire_modal(
        request, BailForm, f'Nouveau bail - {local}', f'/app/locaux/{local_pk}/baux/creer/',
        parent=('local', local), initial={'date_debut': timezone.localdate()},
        redirection=lambda bail: f'/app/baux/{bail.pk}/',
    )


@login_required
def bail_edit_view(request, pk):
    """Modifier un bail (modal HTMX)."""
    bail = get_object_or_404(Bail, pk=pk)
    return _formulaire_modal(
        request, BailForm, f'Modifier bail {bail.local.numero_porte}', f'/app/baux/{pk}/modifier/',
        instance=bail, parent=('local', bail.local),
    )


@login_required
def bail_delete_view(request, pk):
    """Supprimer un bail (modal HTMX), puis revenir a l'immeuble."""
    bail = get_object_or_404(Bail.objects.select_related('local'), pk=pk)
    return _suppression_modal(
        request, bail, f'/app/baux/{pk}/supprimer/',
        redirection=f'/app/immeubles/{bail.local.immeuble_id}/?tab=locaux',
        avertissement=(
            "Les tarifications, occupants, régularisations et ajustements de ce bail "
            "seront supprimés aussi."
        ),
    )


# ─── CRUD BailTarification ──────────────────────────────────────────────────

@login_required
def tarification_create_view(request, bail_pk):
    """Creer une tarification pour un bail (modal HTMX)."""
    bail = get_object_or_404(Bail, pk=bail_pk)
    return _formulaire_modal(
        request, BailTarificationForm, 'Nouvelle tarification',
        f'/app/baux/{bail_pk}/tarifications/creer/',
        parent=('bail', bail), initial={'date_debut': timezone.localdate()},
    )


@login_required
def tarification_edit_view(request, pk):
    """Corriger une tarification (modal HTMX).

    Le modele refuse un chevauchement avec une autre tarification du bail.
    """
    tarif = get_object_or_404(BailTarification.objects.select_related('bail'), pk=pk)
    return _formulaire_modal(
        request, BailTarificationForm, 'Modifier la tarification',
        f'/app/tarifications/{pk}/modifier/', instance=tarif, parent=('bail', tarif.bail),
    )


@login_required
def tarification_delete_view(request, pk):
    """Supprimer une tarification (modal HTMX)."""
    tarif = get_object_or_404(BailTarification.objects.select_related('bail'), pk=pk)
    return _suppression_modal(
        request, tarif, f'/app/tarifications/{pk}/supprimer/',
        avertissement=(
            "Les quittances et régularisations de cette période ne pourront plus être "
            "calculées tant qu'une autre tarification ne la couvre pas."
        ),
    )


# ─── CRUD Occupant ───────────────────────────────────────────────────────────

@login_required
def occupant_create_view(request, bail_pk):
    """Creer un occupant pour un bail (modal HTMX)."""
    bail = get_object_or_404(Bail, pk=bail_pk)
    return _formulaire_modal(
        request, OccupantForm, 'Nouvel occupant', f'/app/baux/{bail_pk}/occupants/creer/',
        parent=('bail', bail),
    )


@login_required
def occupant_edit_view(request, pk):
    """Modifier un occupant (modal HTMX)."""
    occupant = get_object_or_404(Occupant, pk=pk)
    return _formulaire_modal(
        request, OccupantForm, f'Modifier {occupant.nom} {occupant.prenom}',
        f'/app/occupants/{pk}/modifier/', instance=occupant, parent=('bail', occupant.bail),
    )


@login_required
def occupant_delete_view(request, pk):
    """Supprimer un occupant (modal HTMX)."""
    occupant = get_object_or_404(Occupant, pk=pk)
    return _suppression_modal(request, occupant, f'/app/occupants/{pk}/supprimer/')


# ─── CRUD EstimationValeur ──────────────────────────────────────────────────

@login_required
def estimation_create_view(request, immeuble_pk):
    """Creer une estimation pour un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, EstimationValeurForm, f'Nouvelle estimation - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/estimations/creer/',
        parent=('immeuble', immeuble), initial={'date_estimation': timezone.localdate()},
    )


@login_required
def estimation_edit_view(request, pk):
    """Modifier une estimation (modal HTMX)."""
    estimation = get_object_or_404(EstimationValeur.objects.select_related('immeuble'), pk=pk)
    return _formulaire_modal(
        request, EstimationValeurForm, "Modifier l'estimation",
        f'/app/estimations/{pk}/modifier/', instance=estimation,
        parent=('immeuble', estimation.immeuble),
    )


@login_required
def estimation_delete_view(request, pk):
    """Supprimer une estimation (modal HTMX)."""
    estimation = get_object_or_404(EstimationValeur, pk=pk)
    return _suppression_modal(request, estimation, f'/app/estimations/{pk}/supprimer/')


# ─── CRUD CreditImmobilier ──────────────────────────────────────────────────

@login_required
def credit_create_view(request, immeuble_pk):
    """Assistant interactif pour creer un credit immobilier."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)

    if request.method == 'POST':
        try:
            credit = CreditImmobilier(
                immeuble=immeuble,
                nom_banque=request.POST.get('nom_banque', '').strip(),
                numero_pret=request.POST.get('numero_pret', '').strip(),
                capital_emprunte=Decimal(
                    request.POST.get('capital_emprunte_final')
                    or request.POST.get('capital_emprunte') or '0'
                ),
                taux_interet=Decimal(
                    request.POST.get('taux_interet_final')
                    or request.POST.get('taux_interet') or '0'
                ),
                duree_mois=int(
                    request.POST.get('duree_mois_final')
                    or request.POST.get('duree_mois') or '0'
                ),
                date_debut=datetime.strptime(
                    request.POST.get('date_debut') or '', '%Y-%m-%d'
                ).date(),
                type_credit=request.POST.get('type_credit', 'AMORTISSABLE'),
                assurance_mensuelle=Decimal(request.POST.get('assurance_mensuelle') or '0'),
            )
            credit.full_clean()

            # Le credit et son echeancier sont indissociables : soit les deux sont
            # ecrits, soit aucun des deux.
            with transaction.atomic():
                credit.save()
                nb_echeances = CreditGenerator(credit).creer_echeances_en_base()

            messages.success(
                request,
                f'Credit {credit.nom_banque} cree avec succes ({nb_echeances} echeances generees).'
            )
            return redirect('app_immeuble_detail', pk=immeuble.pk)

        except ValidationError as e:
            logger.warning("Donnees de credit invalides : %s", e.message_dict)
            for messages_champ in e.message_dict.values():
                for message in messages_champ:
                    messages.error(request, message)
        except (InvalidOperation, ValueError, TypeError):
            logger.exception("Saisie invalide dans l'assistant credit")
            messages.error(
                request,
                "Saisie invalide : verifiez le capital, le taux, la duree et la date de debut."
            )

    return render(request, 'app/credits/assistant.html', {'immeuble': immeuble})


@login_required
def credit_edit_view(request, pk):
    """Modifier un credit (modal HTMX).

    Si une condition du pret change (taux, duree, capital...), l'echeancier
    stocke en base est recalcule : sinon le bilan fiscal garderait les interets
    de l'ancien pret. Les echeances deja marquees payees sont conservees.
    """
    credit = get_object_or_404(CreditImmobilier, pk=pk)
    action_url = f'/app/credits/{pk}/modifier/'
    form = CreditImmobilierForm(
        request.POST if request.method == 'POST' else None, instance=credit,
    )
    _parent_fixe(form, 'immeuble')

    if request.method == 'POST' and form.is_valid():
        conditions_changees = set(form.changed_data) & set(CreditGenerator.CHAMPS_ECHEANCIER)
        with transaction.atomic():
            credit = form.save()
            if conditions_changees or not credit.echeances.exists():
                nb = CreditGenerator(credit).creer_echeances_en_base()
                messages.success(request, f"Echeancier recalcule ({nb} echeances).")
        return _modal_success()
    return _modal_form_response(request, form, f'Modifier credit {credit.nom_banque}', action_url)


@login_required
def credit_delete_view(request, pk):
    """Supprimer un credit (modal HTMX)."""
    credit = get_object_or_404(CreditImmobilier, pk=pk)
    return _suppression_modal(request, credit, f'/app/credits/{pk}/supprimer/')


# ─── CRUD Depense (complet) ────────────────────────────────────────────────

@login_required
def depense_create_view(request, immeuble_pk):
    """Creer une depense pour un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    initial = {'date': timezone.localdate()}
    cle = immeuble.cles_repartition.filter(pk=request.GET.get('cle') or 0).first()
    titre = f'Nouvelle depense - {immeuble.nom}'
    if cle:  # bouton « Nouvelle facture d'eau » de l'onglet Eau
        initial.update(cle_repartition=cle, libelle=f"Facture {cle.nom.lower()}")
        titre = f"Nouvelle facture - {cle.nom} (période et m³ du compteur général)"
    return _formulaire_modal(
        request, DepenseForm, titre,
        f'/app/immeubles/{immeuble_pk}/depenses/creer/',
        parent=('immeuble', immeuble), initial=initial,
        form_kwargs={'immeuble': immeuble},
    )


@login_required
def depense_edit_view(request, pk):
    """Modifier une depense (modal HTMX)."""
    depense = get_object_or_404(Depense, pk=pk)
    releve = _releve_lie(depense)
    if releve:  # fiche tenue à jour par son relevé de copropriété : on modifie le relevé
        return releve_copro_edit_view(request, releve.pk)
    return _formulaire_modal(
        request, DepenseForm, 'Modifier depense', f'/app/depenses/{pk}/modifier/',
        instance=depense, parent=('immeuble', depense.immeuble),
        form_kwargs={'immeuble': depense.immeuble},
    )


@login_required
def depense_delete_view(request, pk):
    """Supprimer une depense (modal HTMX)."""
    depense = get_object_or_404(Depense, pk=pk)
    releve = _releve_lie(depense)
    if releve:
        return releve_copro_delete_view(request, releve.pk)
    return _suppression_modal(request, depense, f'/app/depenses/{pk}/supprimer/',
                              avant_suppression=_effacer_justificatif)


# ─── Relevés de copropriété (appels du syndic, solde d'exercice) ─────────

def _releve_lie(fiche):
    """Relevé de copropriété qui a créé cette dépense ou cette charge (None sinon)."""
    from django.db.models import Q
    if isinstance(fiche, Depense):
        filtre = Q(depense=fiche)
    else:
        filtre = Q(charge=fiche) | Q(charge_fonds=fiche)
    return ReleveCopropriete.objects.filter(filtre).first()


@login_required
def releve_copro_create_view(request, immeuble_pk):
    """Enregistrer une ligne du compte du syndic (modal HTMX)."""
    from core import copropriete

    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    aujourd_hui = timezone.localdate()
    if request.GET.get('nature') == 'SOLDE':
        # Solde arrêté cette année : exercice de l'année précédente
        nature, titre = 'SOLDE', f"Solde de l'exercice - {immeuble.nom}"
        debut, fin = date(aujourd_hui.year - 1, 1, 1), date(aujourd_hui.year - 1, 12, 31)
    else:
        nature, titre = 'PROVISION', f'Appel du syndic - {immeuble.nom}'
        mois = 3 * ((aujourd_hui.month - 1) // 3) + 1
        debut = date(aujourd_hui.year, mois, 1)
        fin = date(aujourd_hui.year + (mois == 10), (mois + 3 - 1) % 12 + 1, 1) - timedelta(days=1)
    return _formulaire_modal(
        request, ReleveCoproprieteForm, titre, f'/app/immeubles/{immeuble_pk}/copropriete/creer/',
        parent=('immeuble', immeuble), form_kwargs={'immeuble': immeuble},
        initial={'nature': nature, 'date': aujourd_hui, 'date_debut': debut, 'date_fin': fin,
                 'cle_repartition': copropriete.cle_par_defaut(immeuble, creer=False)},
    )


@login_required
def releve_copro_edit_view(request, pk):
    """Modifier un relevé de copropriété (modal HTMX)."""
    releve = get_object_or_404(ReleveCopropriete, pk=pk)
    return _formulaire_modal(
        request, ReleveCoproprieteForm, 'Modifier le relevé de copropriété', f'/app/copropriete/{pk}/modifier/',
        instance=releve, parent=('immeuble', releve.immeuble), form_kwargs={'immeuble': releve.immeuble},
    )


@login_required
def releve_copro_delete_view(request, pk):
    """Supprimer un relevé de copropriété et ses fiches (modal HTMX)."""
    releve = get_object_or_404(ReleveCopropriete, pk=pk)
    return _suppression_modal(
        request, releve, f'/app/copropriete/{pk}/supprimer/',
        avertissement="La dépense locative et les charges créées à partir de ce relevé seront supprimées aussi.",
    )


# ─── CRUD CleRepartition ──────────────────────────────────────────────────

@login_required
def cle_create_view(request, immeuble_pk):
    """Creer une cle de repartition pour un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, CleRepartitionForm, f'Nouvelle cle - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/cles/creer/', parent=('immeuble', immeuble),
        form_kwargs={'immeuble': immeuble},
    )


@login_required
def cle_edit_view(request, pk):
    """Modifier une cle de repartition (modal HTMX)."""
    cle = get_object_or_404(CleRepartition, pk=pk)
    return _formulaire_modal(
        request, CleRepartitionForm, f'Modifier {cle.nom}', f'/app/cles/{pk}/modifier/',
        instance=cle, parent=('immeuble', cle.immeuble), form_kwargs={'immeuble': cle.immeuble},
    )


@login_required
def cle_delete_view(request, pk):
    """Supprimer une cle de repartition (modal HTMX)."""
    cle = get_object_or_404(CleRepartition, pk=pk)
    return _suppression_modal(request, cle, f'/app/cles/{pk}/supprimer/')


# ─── CRUD QuotePart ────────────────────────────────────────────────────────

@login_required
def quotepart_create_view(request, cle_pk):
    """Creer une quote-part pour une cle (modal HTMX)."""
    cle = get_object_or_404(CleRepartition, pk=cle_pk)
    return _formulaire_modal(
        request, QuotePartForm, f'Nouvelle quote-part - {cle.nom}',
        f'/app/cles/{cle_pk}/quotesparts/creer/',
        parent=('cle', cle), form_kwargs={'cle': cle},
    )


@login_required
def quotepart_edit_view(request, pk):
    """Modifier une quote-part (modal HTMX)."""
    qp = get_object_or_404(QuotePart, pk=pk)
    return _formulaire_modal(
        request, QuotePartForm, f'Modifier quote-part {qp.local}',
        f'/app/quotesparts/{pk}/modifier/',
        instance=qp, parent=('cle', qp.cle), form_kwargs={'cle': qp.cle},
    )


@login_required
def quotepart_delete_view(request, pk):
    """Supprimer une quote-part (modal HTMX)."""
    qp = get_object_or_404(QuotePart, pk=pk)
    return _suppression_modal(request, qp, f'/app/quotesparts/{pk}/supprimer/')


# ─── CRUD Consommation ─────────────────────────────────────────────────────

@login_required
def consommation_create_view(request, immeuble_pk):
    """Creer un releve compteur (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    initial = {'date_releve': timezone.localdate()}
    local = immeuble.locaux.filter(pk=request.GET.get('local') or 0).first()
    cle = immeuble.cles_repartition.filter(pk=request.GET.get('cle') or 0).first()
    if local and cle:
        # Le nouveau relevé part du précédent : il ne reste que l'index du jour à saisir.
        initial.update(local=local, cle_repartition=cle)
        precedent = Consommation.objects.filter(local=local, cle_repartition=cle).order_by(
            '-date_releve', '-pk').first()
        if precedent:
            initial.update(date_debut=precedent.date_releve, index_debut=precedent.index_fin)
    return _formulaire_modal(
        request, ConsommationForm, f'Nouveau releve - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/consommations/creer/',
        initial=initial, form_kwargs={'immeuble': immeuble},
    )


@login_required
def consommation_edit_view(request, pk):
    """Modifier un releve compteur (modal HTMX)."""
    conso = get_object_or_404(Consommation, pk=pk)
    return _formulaire_modal(
        request, ConsommationForm, 'Modifier releve compteur',
        f'/app/consommations/{pk}/modifier/',
        instance=conso, form_kwargs={'immeuble': conso.local.immeuble},
    )


@login_required
def consommation_delete_view(request, pk):
    """Supprimer un releve compteur (modal HTMX)."""
    conso = get_object_or_404(Consommation, pk=pk)
    return _suppression_modal(request, conso, f'/app/consommations/{pk}/supprimer/')


# ─── CRUD Regularisation ──────────────────────────────────────────────────

@login_required
def regularisation_create_view(request, bail_pk):
    """Creer une regularisation pour un bail (modal HTMX)."""
    bail = get_object_or_404(Bail, pk=bail_pk)
    return _formulaire_modal(
        request, RegularisationForm, 'Nouvelle regularisation',
        f'/app/baux/{bail_pk}/regularisations/creer/', parent=('bail', bail),
    )


@login_required
def regularisation_edit_view(request, pk):
    """Modifier une regularisation (modal HTMX)."""
    regul = get_object_or_404(Regularisation, pk=pk)
    return _formulaire_modal(
        request, RegularisationForm, 'Modifier regularisation',
        f'/app/regularisations/{pk}/modifier/', instance=regul, parent=('bail', regul.bail),
    )


@login_required
def regularisation_delete_view(request, pk):
    """Supprimer une regularisation (modal HTMX)."""
    regul = get_object_or_404(Regularisation, pk=pk)
    return _suppression_modal(request, regul, f'/app/regularisations/{pk}/supprimer/')


# ─── CRUD Ajustement ──────────────────────────────────────────────────────

@login_required
def ajustement_create_view(request, bail_pk):
    """Creer un ajustement pour un bail (modal HTMX)."""
    bail = get_object_or_404(Bail, pk=bail_pk)
    return _formulaire_modal(
        request, AjustementForm, 'Nouvel ajustement', f'/app/baux/{bail_pk}/ajustements/creer/',
        parent=('bail', bail), initial={'date': timezone.localdate()},
    )


@login_required
def ajustement_edit_view(request, pk):
    """Modifier un ajustement (modal HTMX)."""
    ajust = get_object_or_404(Ajustement, pk=pk)
    return _formulaire_modal(
        request, AjustementForm, 'Modifier ajustement', f'/app/ajustements/{pk}/modifier/',
        instance=ajust, parent=('bail', ajust.bail),
    )


@login_required
def ajustement_delete_view(request, pk):
    """Supprimer un ajustement (modal HTMX)."""
    ajust = get_object_or_404(Ajustement, pk=pk)
    return _suppression_modal(request, ajust, f'/app/ajustements/{pk}/supprimer/')


# ─── Vue detail Cle de repartition ─────────────────────────────────────────

@login_required
def cle_detail_view(request, pk):
    """Vue detaillee d'une cle de repartition avec ses quotes-parts."""
    cle = get_object_or_404(
        CleRepartition.objects.select_related('immeuble').prefetch_related(
            'quote_parts__local',
        ),
        pk=pk,
    )
    total_tantiemes = sum(float(qp.valeur) for qp in cle.quote_parts.all())
    quotes_data = []
    for qp in cle.quote_parts.all():
        pct = (float(qp.valeur) / total_tantiemes * 100) if total_tantiemes else 0
        quotes_data.append({
            'qp': qp,
            'pourcentage': round(pct, 1),
        })

    context = {
        'cle': cle,
        'immeuble': cle.immeuble,
        'quotes_data': quotes_data,
        'total_tantiemes': total_tantiemes,
    }
    return render(request, 'app/charges/cle_detail.html', context)


# ═══════════════════════════════════════════════════════════════════════════════
# Patrimoine
# ═══════════════════════════════════════════════════════════════════════════════

@login_required
def patrimoine_dashboard_view(request):
    """Dashboard patrimoine global avec graphiques."""

    immeubles = Immeuble.objects.all().prefetch_related(
        'credits', 'locaux__baux__tarifications', 'estimations',
    )

    immeubles_data = []
    total_valeur = Decimal('0')
    total_crd = Decimal('0')
    total_cashflow = Decimal('0')
    total_locaux = 0

    for immeuble in immeubles:
        valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
        crd = PatrimoineCalculator.get_capital_restant_du(immeuble)
        cashflow = RentabiliteCalculator.get_cashflow_mensuel(immeuble)
        rendement = RentabiliteCalculator.get_rendement_brut(immeuble)
        nb_locaux = immeuble.locaux.count()

        total_valeur += valeur
        total_crd += crd
        total_cashflow += cashflow
        total_locaux += nb_locaux

        immeubles_data.append({
            'id': immeuble.id,
            'nom': immeuble.nom,
            'valeur_actuelle': float(valeur),
            'capital_restant_du': float(crd),
            'valeur_nette': float(valeur - crd),
            'rendement_brut': rendement,
            'cashflow': float(cashflow),
        })

    # Projection 10 ans
    today = timezone.localdate()
    projection_labels = []
    projection_valeurs = []
    projection_crd = []
    projection_nette = []

    for i in range(11):
        annee = today.year + i
        projection_labels.append(str(annee))
        valeur_projetee = float(total_valeur) * float(TAUX_REVALORISATION_ANNUEL ** i)
        projection_valeurs.append(round(valeur_projetee, 0))
        target_date = date(annee, 12, 31)
        crd_projete = float(sum(
            (credit.get_capital_restant_du_at(target_date)
             for immeuble in immeubles
             for credit in immeuble.credits.all()),
            Decimal('0'),
        ))
        projection_crd.append(round(crd_projete, 0))
        projection_nette.append(round(valeur_projetee - crd_projete, 0))

    context = {
        'immeubles_data': immeubles_data,
        'total_valeur': total_valeur,
        'total_crd': total_crd,
        'total_valeur_nette': total_valeur - total_crd,
        'total_cashflow': total_cashflow,
        'nb_immeubles': immeubles.count(),
        'nb_locaux': total_locaux,
        'immeubles_data_json': immeubles_data,
        'projection_data_json': {
            'labels': projection_labels,
            'valeurs': projection_valeurs,
            'crd': projection_crd,
            'nette': projection_nette,
        },
        'taux_revalorisation': TAUX_REVALORISATION_ANNUEL,
    }

    return render(request, 'app/patrimoine/dashboard.html', context)


@login_required
def bilan_fiscal_view(request, pk):
    """Bilan fiscal d'un immeuble pour une annee donnee."""
    immeuble = get_object_or_404(
        Immeuble.objects.prefetch_related('credits__echeances', 'credits__interets_reels', 'charges_fiscales'),
        pk=pk,
    )

    annee = annee_demandee(request, timezone.localdate().year - 1)
    bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)

    # Detail credits (intérêts : attestation de la banque si saisie, sinon échéancier)
    credits_details = []
    for credit in immeuble.credits.all():
        echeances_annee = [e for e in credit.echeances.all() if e.date_echeance.year == annee]
        interets, source = RentabiliteCalculator.interets_du_credit(credit, annee)
        interets_calcules = sum((e.interets for e in echeances_annee), Decimal('0'))
        assurance = sum((e.assurance for e in echeances_annee), Decimal('0'))
        credits_details.append({
            'credit': credit,
            'banque': credit.nom_banque,
            'nb_echeances': len(echeances_annee),
            'interets': interets,
            'source': source,
            'interets_calcules': interets_calcules,
            'assurance': assurance,
            'total': interets + assurance,
        })

    total_interets = sum((c['interets'] for c in credits_details), Decimal('0'))
    total_assurance = sum((c['assurance'] for c in credits_details), Decimal('0'))

    # Charges manuelles
    charges_manuelles = immeuble.charges_fiscales.filter(annee=annee)
    charges_par_type = {}
    for charge in charges_manuelles:
        type_display = charge.get_type_charge_display()
        if type_display not in charges_par_type:
            charges_par_type[type_display] = []
        charges_par_type[type_display].append({
            'libelle': charge.libelle or type_display,
            'montant': float(charge.montant),
            'justificatif': charge.justificatif.url if charge.justificatif else None,
        })

    # Annees disponibles
    annees_credits = set()
    for credit in immeuble.credits.all():
        for echeance in credit.echeances.all():
            annees_credits.add(echeance.date_echeance.year)
    annees_disponibles = sorted(annees_credits, reverse=True)
    if not annees_disponibles:
        annees_disponibles = [timezone.localdate().year - 1, timezone.localdate().year]

    context = {
        'immeuble': immeuble,
        'annee': annee,
        'bilan': bilan,
        'credits_details': credits_details,
        'total_interets': total_interets,
        'total_assurance': total_assurance,
        'total_credits': total_interets + total_assurance,
        'charges_par_type': charges_par_type,
        'annees_disponibles': annees_disponibles,
    }

    return render(request, 'app/patrimoine/bilan_fiscal.html', context)


# ═══════════════════════════════════════════════════════════════════════════════
# Ecrans repris de l'ancienne interface d'administration
# ═══════════════════════════════════════════════════════════════════════════════

# ─── Proprietaires ─────────────────────────────────────────────────────────

@login_required
def proprietaires_view(request):
    """Liste des proprietaires / bailleurs (nom imprime sur les documents)."""
    proprietaires = Proprietaire.objects.prefetch_related('immeubles').order_by('nom')
    return render(request, 'app/proprietaires/liste.html', {'proprietaires': proprietaires})


@login_required
def proprietaire_create_view(request):
    """Creer un proprietaire (modal HTMX)."""
    return _formulaire_modal(
        request, ProprietaireForm, 'Nouveau proprietaire', '/app/proprietaires/creer/',
    )


@login_required
def proprietaire_edit_view(request, pk):
    """Modifier un proprietaire (modal HTMX)."""
    proprietaire = get_object_or_404(Proprietaire, pk=pk)
    return _formulaire_modal(
        request, ProprietaireForm, f'Modifier {proprietaire.nom}',
        f'/app/proprietaires/{pk}/modifier/', instance=proprietaire,
    )


@login_required
def proprietaire_delete_view(request, pk):
    """Supprimer un proprietaire (modal HTMX). Ses immeubles sont conserves."""
    proprietaire = get_object_or_404(Proprietaire, pk=pk)
    return _suppression_modal(
        request, proprietaire, f'/app/proprietaires/{pk}/supprimer/',
        avertissement=(
            "Ses immeubles sont conservés mais n'auront plus de propriétaire : les "
            "documents afficheront alors l'adresse de l'immeuble comme bailleur."
        ),
    )


# ─── Charges fiscales ──────────────────────────────────────────────────────

def _effacer_justificatif(objet):
    """Supprime du disque le justificatif d'une charge ou d'une dépense.

    Sauf s'il sert encore ailleurs : une facture classée par Claude partage son
    fichier entre la pièce reçue, la dépense et la charge fiscale.
    """
    from core.models import fichier_encore_utilise

    if objet.justificatif and not fichier_encore_utilise(objet.justificatif.name, sauf=objet):
        objet.justificatif.delete(save=False)


@login_required
def charge_fiscale_create_view(request, immeuble_pk):
    """Creer une charge fiscale deductible, avec justificatif (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, ChargeFiscaleForm, f'Nouvelle charge non récupérable - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/charges-fiscales/creer/',
        parent=('immeuble', immeuble), initial={'date_facture': timezone.localdate()},
    )


@login_required
def charge_fiscale_edit_view(request, pk):
    """Modifier une charge fiscale (modal HTMX)."""
    charge = get_object_or_404(ChargeFiscale.objects.select_related('immeuble'), pk=pk)
    releve = _releve_lie(charge)
    if releve:
        return releve_copro_edit_view(request, releve.pk)
    return _formulaire_modal(
        request, ChargeFiscaleForm, 'Modifier la charge non récupérable',
        f'/app/charges-fiscales/{pk}/modifier/', instance=charge,
        parent=('immeuble', charge.immeuble),
    )


@login_required
def charge_fiscale_delete_view(request, pk):
    """Supprimer une charge fiscale et son justificatif (modal HTMX)."""
    charge = get_object_or_404(ChargeFiscale, pk=pk)
    releve = _releve_lie(charge)
    if releve:
        return releve_copro_delete_view(request, releve.pk)
    return _suppression_modal(
        request, charge, f'/app/charges-fiscales/{pk}/supprimer/',
        avant_suppression=_effacer_justificatif,
    )


# ─── Amortissements (LMNP) ─────────────────────────────────────────────────

@login_required
def amortissement_create_view(request, immeuble_pk):
    """Creer un amortissement (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, AmortissementForm, f'Nouvel amortissement - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/amortissements/creer/', parent=('immeuble', immeuble),
    )


@login_required
def amortissement_edit_view(request, pk):
    """Modifier un amortissement (modal HTMX)."""
    amort = get_object_or_404(Amortissement.objects.select_related('immeuble'), pk=pk)
    return _formulaire_modal(
        request, AmortissementForm, "Modifier l'amortissement",
        f'/app/amortissements/{pk}/modifier/', instance=amort,
        parent=('immeuble', amort.immeuble),
    )


@login_required
def amortissement_delete_view(request, pk):
    """Supprimer un amortissement (modal HTMX)."""
    amort = get_object_or_404(Amortissement, pk=pk)
    return _suppression_modal(request, amort, f'/app/amortissements/{pk}/supprimer/')


# ─── Vacances locatives ────────────────────────────────────────────────────

@login_required
def vacance_create_view(request, immeuble_pk):
    """Declarer une periode de vacance d'un local (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, VacanceLocativeForm, f'Nouvelle vacance - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/vacances/creer/',
        initial={'date_debut': timezone.localdate()}, form_kwargs={'immeuble': immeuble},
    )


@login_required
def vacance_edit_view(request, pk):
    """Modifier une periode de vacance (modal HTMX)."""
    vacance = get_object_or_404(VacanceLocative.objects.select_related('local'), pk=pk)
    return _formulaire_modal(
        request, VacanceLocativeForm, 'Modifier la vacance', f'/app/vacances/{pk}/modifier/',
        instance=vacance, form_kwargs={'immeuble': vacance.local.immeuble},
    )


@login_required
def vacance_delete_view(request, pk):
    """Supprimer une periode de vacance (modal HTMX)."""
    vacance = get_object_or_404(VacanceLocative, pk=pk)
    return _suppression_modal(request, vacance, f'/app/vacances/{pk}/supprimer/')


# ─── Echeancier d'un credit ────────────────────────────────────────────────

@login_required
def credit_detail_view(request, pk):
    """Echeancier complet d'un credit, avec suivi des echeances payees, ses
    recalages sur les chiffres de la banque et les interets reels par annee."""
    credit = get_object_or_404(CreditImmobilier.objects.select_related('immeuble'), pk=pk)
    echeances = list(credit.echeances.order_by('numero_echeance'))
    aujourd_hui = timezone.localdate()

    # Ecart de chaque recalage : restant du calcule par l'application juste avant
    # d'etre remplace par celui de la banque.
    recalages = list(credit.recalages.all())
    ecarts = {}
    if recalages:
        try:
            ecarts = {ligne['date_echeance']: ligne['recalage']
                      for ligne in CreditGenerator(credit).generer_echeancier() if 'recalage' in ligne}
        except ErreurEcheancier as erreur:
            messages.error(request, f"Recalages incoherents : {erreur}")
    for recalage in recalages:
        recalage.calcul = ecarts.get(recalage.date)

    interets_par_annee = {}
    for e in echeances:
        annee = e.date_echeance.year
        interets_par_annee[annee] = interets_par_annee.get(annee, Decimal('0')) + e.interets
    interets_reels = list(credit.interets_reels.all())
    for reel in interets_reels:
        reel.calcules = interets_par_annee.get(reel.annee)
        reel.ecart = reel.montant - reel.calcules if reel.calcules is not None else None

    mensualite_ha, origine_mensualite = credit.mensualite_et_origine()
    return render(request, 'app/credits/detail.html', {
        'credit': credit,
        'immeuble': credit.immeuble,
        'echeances': echeances,
        'aujourd_hui': aujourd_hui,
        'nb_payees': sum(1 for e in echeances if e.payee),
        'nb_passees_non_payees': sum(
            1 for e in echeances if not e.payee and e.date_echeance <= aujourd_hui
        ),
        'recalages': recalages,
        'dates_recalage': set(ecarts),
        'interets_reels': interets_reels,
        'mensualite_hors_assurance': mensualite_ha,
        'origine_mensualite': origine_mensualite,
    })


# ─── Recalages et interets reels d'un credit ───────────────────────────────

def _recalculer_echeancier(request, credit):
    """Recalcule l'echeancier en base (echeances payees conservees). Une
    impossibilite devient une ValidationError : rien n'est enregistre."""
    try:
        nb = CreditGenerator(credit).creer_echeances_en_base()
    except ErreurEcheancier as erreur:
        raise ValidationError(str(erreur))
    messages.success(request, f"Échéancier recalculé ({nb} échéances).")


def _derniere_echeance_passee(credit):
    return (credit.echeances.filter(date_echeance__lte=timezone.localdate())
            .order_by('-date_echeance').values_list('date_echeance', flat=True).first())


@login_required
def recalage_create_view(request, credit_pk):
    """Recaler un credit sur les chiffres reels de la banque (modal HTMX)."""
    credit = get_object_or_404(CreditImmobilier, pk=credit_pk)
    return _formulaire_modal(
        request, RecalageCreditForm, f'Recaler le crédit {credit.nom_banque} sur les chiffres de la banque',
        f'/app/credits/{credit_pk}/recalages/creer/',
        parent=('credit', credit), initial={'date': _derniere_echeance_passee(credit)},
        apres=lambda recalage: _recalculer_echeancier(request, recalage.credit),
    )


@login_required
def recalage_edit_view(request, pk):
    """Modifier un recalage (modal HTMX) : l'echeancier est recalcule."""
    recalage = get_object_or_404(RecalageCredit.objects.select_related('credit'), pk=pk)
    return _formulaire_modal(
        request, RecalageCreditForm, f'Modifier le recalage du {recalage.date:%d/%m/%Y}',
        f'/app/recalages/{pk}/modifier/', instance=recalage, parent=('credit', recalage.credit),
        apres=lambda r: _recalculer_echeancier(request, r.credit),
    )


@login_required
def recalage_delete_view(request, pk):
    """Supprimer un recalage (modal HTMX) : l'echeancier est recalcule sans lui."""
    recalage = get_object_or_404(RecalageCredit.objects.select_related('credit'), pk=pk)
    return _suppression_modal(
        request, recalage, f'/app/recalages/{pk}/supprimer/',
        avertissement="L'échéancier sera recalculé sans ce recalage (les échéances payées restent cochées).",
        verification=CreditGenerator.suppression_recalage_impossible,
        apres_suppression=lambda r: _recalculer_echeancier(request, r.credit),
    )


@login_required
def interets_reels_create_view(request, credit_pk):
    """Saisir les interets d'une annee d'apres l'attestation fiscale (modal HTMX)."""
    credit = get_object_or_404(CreditImmobilier, pk=credit_pk)
    return _formulaire_modal(
        request, InteretsReelsCreditForm, f"Intérêts réels d'une année - {credit.nom_banque}",
        f'/app/credits/{credit_pk}/interets-reels/creer/',
        parent=('credit', credit), initial={'annee': timezone.localdate().year - 1},
    )


@login_required
def interets_reels_edit_view(request, pk):
    """Modifier les interets reels d'une annee (modal HTMX)."""
    reel = get_object_or_404(InteretsReelsCredit.objects.select_related('credit'), pk=pk)
    return _formulaire_modal(
        request, InteretsReelsCreditForm, f"Intérêts réels {reel.annee} - {reel.credit.nom_banque}",
        f'/app/interets-reels/{pk}/modifier/', instance=reel, parent=('credit', reel.credit),
    )


@login_required
def interets_reels_delete_view(request, pk):
    """Supprimer les interets reels d'une annee : le bilan fiscal reprend le calcul."""
    reel = get_object_or_404(InteretsReelsCredit.objects.select_related('credit'), pk=pk)
    return _suppression_modal(
        request, reel, f'/app/interets-reels/{pk}/supprimer/',
        avertissement=f"Le bilan fiscal {reel.annee} reprendra les intérêts calculés par l'échéancier.",
    )


@login_required
@require_POST
def echeance_basculer_view(request, pk):
    """Coche / decoche « payee » sur une echeance."""
    echeance = get_object_or_404(EcheanceCredit, pk=pk)
    echeance.payee = not echeance.payee
    echeance.date_paiement = echeance.date_echeance if echeance.payee else None
    echeance.save(update_fields=['payee', 'date_paiement'])
    url = resolve_url('app_credit_detail', pk=echeance.credit_id)
    return redirect(f"{url}#echeance-{echeance.pk}")


@login_required
@require_POST
def credit_payer_echeances_passees_view(request, pk):
    """Marque payees toutes les echeances dont la date est passee."""
    credit = get_object_or_404(CreditImmobilier, pk=pk)
    a_marquer = list(credit.echeances.filter(
        payee=False, date_echeance__lte=timezone.localdate(),
    ))
    for echeance in a_marquer:
        echeance.payee = True
        echeance.date_paiement = echeance.date_echeance
    EcheanceCredit.objects.bulk_update(a_marquer, ['payee', 'date_paiement'])
    messages.success(request, f"{len(a_marquer)} echeance(s) marquee(s) payee(s).")
    return redirect('app_credit_detail', pk=credit.pk)


# ─── Quittances du mois (ZIP) ──────────────────────────────────────────────

@login_required
@require_POST
def quittances_zip_view(request, pk):
    """Toutes les quittances d'un mois pour les baux d'un immeuble, en un ZIP."""
    from core.pdf_generator import generer_zip_quittances

    immeuble = get_object_or_404(
        Immeuble.objects.prefetch_related(
            'locaux__baux__tarifications', 'locaux__baux__occupants',
        ),
        pk=pk,
    )
    retour = f"{resolve_url('app_immeuble_detail', pk=pk)}?tab=locaux"
    try:
        debut_mois = datetime.strptime(request.POST.get('mois', ''), '%Y-%m').date()
    except ValueError:
        messages.error(request, "Mois invalide.")
        return redirect(retour)

    contenu, nb_quittances, erreurs = generer_zip_quittances(immeuble, debut_mois)
    if not nb_quittances:
        detail = " ".join(erreurs) if erreurs else "Aucun bail sur ce mois."
        messages.error(
            request,
            f"Aucune quittance generee pour {debut_mois.strftime('%m/%Y')}. {detail}",
        )
        return redirect(retour)

    nom = f"Quittances_{immeuble.pk}_{debut_mois.strftime('%Y-%m')}.zip"
    reponse = HttpResponse(contenu, content_type='application/zip')
    reponse['Content-Disposition'] = f'attachment; filename="{nom}"'
    return reponse


# ─── Mot de passe ──────────────────────────────────────────────────────────

class MotDePasseView(PasswordChangeView):
    """Changement de mot de passe de l'utilisateur connecte.

    PasswordChangeView garde la session ouverte apres le changement.
    """
    form_class = MotDePasseForm
    template_name = 'app/auth/mot_de_passe.html'
    success_url = reverse_lazy('app_dashboard')

    def form_valid(self, form):
        messages.success(self.request, "Mot de passe modifie.")
        return super().form_valid(form)


# ═══════════════════════════════════════════════════════════════════════════════
# Connecteur Claude : documents, archives du NAS, réglages
# ═══════════════════════════════════════════════════════════════════════════════

@login_required
def document_lien_view(request, jeton):
    """Lien de téléchargement donné par Claude : refabrique le PDF décrit par le jeton signé.

    Le jeton est infalsifiable et expire après 7 jours ; la page exige d'être
    connecté. Elle n'enregistre jamais rien (une régularisation n'est enregistrée
    que par l'outil de Claude, et seulement si on le lui demande).
    """
    from django.core import signing
    from core import documents

    try:
        params = documents.params_du_jeton(jeton)
    except signing.SignatureExpired:
        return HttpResponse("Ce lien a expiré : redemandez le document à Claude.", status=410,
                            content_type='text/plain; charset=utf-8')
    except signing.BadSignature:
        raise Http404("Lien invalide")
    try:
        document = documents.produire_document(params, enregistrer_regularisation=False)
    except documents.ErreurDocument as erreur:
        return HttpResponse(str(erreur), status=400, content_type='text/plain; charset=utf-8')

    reponse = HttpResponse(document['pdf'], content_type='application/pdf')
    reponse['Content-Disposition'] = _disposition('inline', document['nom_fichier'])
    return reponse


# ─── Documents générés (copies gardées des PDF fabriqués) ─────────────────

@login_required
def document_genere_fichier_view(request, pk):
    """Ouvre la copie gardée d'un document (PDF) dans le navigateur."""
    import os
    from django.http import FileResponse

    copie = get_object_or_404(DocumentGenere, pk=pk)
    if not copie.fichier or not copie.fichier.storage.exists(copie.fichier.name):
        raise Http404("Fichier introuvable")
    reponse = FileResponse(copie.fichier.open('rb'), content_type='application/pdf')
    reponse['Content-Disposition'] = _disposition('inline', os.path.basename(copie.fichier.name))
    return reponse


@login_required
@require_POST
def document_genere_regenerer_view(request, pk):
    """Refait le document avec les données actuelles et renvoie la liste à jour (HTMX)."""
    from core import documents

    copie = get_object_or_404(DocumentGenere, pk=pk)
    bail = copie.bail
    try:
        copie, modifies = documents.regenerer(copie)
        if modifies is None:
            message, alerte = f"« {copie.libelle} » refait avec les données actuelles.", False
        elif modifies:
            message, alerte = (f"« {copie.libelle} » refait : les montants ont changé depuis la "
                               "version précédente.", True)
        else:
            message, alerte = f"« {copie.libelle} » refait : montants identiques.", False
        if copie.params.get('enregistrer_regularisation'):
            message += " L'historique des régularisations du bail est mis à jour aussi."
        if copie.resume.get('attention'):
            message, alerte = f"{message} ATTENTION : {copie.resume['attention']}", True
    except documents.ErreurDocument as erreur:
        message, alerte = f"Impossible de regénérer ce document : {erreur}", True
    return render(request, 'app/baux/_documents_generes.html', {
        'bail': bail, 'documents_generes': bail.documents_generes.all(),
        'message': message, 'alerte': alerte,
    })


@login_required
def document_genere_supprimer_view(request, pk):
    """Supprime la copie gardée (et son fichier) ; le document peut toujours être refait."""
    copie = get_object_or_404(DocumentGenere, pk=pk)
    return _suppression_modal(
        request, copie, f'/app/documents-generes/{pk}/supprimer/',
        redirection=f'/app/baux/{copie.bail_id}/?tab=documents',
        avertissement="Seule la copie gardée dans l'application est supprimée (et pas une "
                      "régularisation enregistrée dans l'historique).",
    )


def _disposition(mode, nom_fichier):
    """En-tête Content-Disposition avec un nom de fichier accentué (RFC 6266)."""
    from urllib.parse import quote
    nom_ascii = nom_fichier.encode('ascii', 'replace').decode().replace('?', '_').replace('"', '')
    return f'{mode}; filename="{nom_ascii}"; filename*=UTF-8\'\'{quote(nom_fichier)}'


# Types ouverts directement dans le navigateur ; tout le reste est téléchargé,
# pour qu'un fichier HTML des archives ne s'exécute jamais dans l'application.
TYPES_AFFICHABLES = {'.pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg',
                     '.jpeg': 'image/jpeg', '.txt': 'text/plain; charset=utf-8'}


@login_required
def archives_fichier_view(request):
    """Ouvre un fichier des archives du NAS (lecture seule)."""
    from django.http import FileResponse
    from core import archives

    try:
        chemin = archives.fichier_lisible(request.GET.get('chemin', ''))
    except archives.ErreurArchives:
        raise Http404("Fichier introuvable")
    type_contenu = TYPES_AFFICHABLES.get(chemin.suffix.lower())
    reponse = FileResponse(open(chemin, 'rb'), content_type=type_contenu or 'application/octet-stream')
    reponse['Content-Disposition'] = _disposition('inline' if type_contenu else 'attachment', chemin.name)
    return reponse


@login_required
def reglages_view(request):
    """Réglages : connexions de Claude, e-mails, sauvegardes, archives du NAS."""
    from core import archives, envois, oauth, sauvegardes
    from core.forms import ReglagesEmailForm, ReglagesSauvegardeForm
    from core.models import EnvoiEmail, JetonOAuth, Reglages

    reglages = Reglages.charger()
    # Adresse publique de l'application, pour les liens des e-mails de rappel.
    adresse = oauth.url_base(request)
    if not settings.DEBUG and reglages.adresse_publique != adresse:
        reglages.adresse_publique = adresse
        reglages.save(update_fields=['adresse_publique'])
    form_sauvegarde = ReglagesSauvegardeForm(instance=reglages)
    form_email = ReglagesEmailForm(instance=reglages)

    if request.method == 'POST':
        if request.POST.get('retirer_connexion'):
            JetonOAuth.objects.filter(pk=request.POST['retirer_connexion']).delete()
            messages.success(request, "Connexion de Claude retirée : il devra être autorisé à nouveau.")
            return redirect('app_reglages')
        if 'sauvegarder_maintenant' in request.POST:
            reussite, message = sauvegardes.executer(reglages)
            (messages.success if reussite else messages.error)(request, message)
            return redirect('app_reglages')
        if 'enregistrer_email' in request.POST:
            form_email = ReglagesEmailForm(request.POST, instance=reglages)
            if form_email.is_valid():
                form_email.save()
                messages.success(request, "Réglages des e-mails enregistrés.")
                return redirect('app_reglages')
        if 'tester_email' in request.POST:
            envoi = envois.envoyer_test(reglages)
            if envoi.reussi:
                messages.success(request, f"E-mail de test envoyé à {reglages.email_adresse} : vérifiez votre boîte.")
            else:
                messages.error(request, envoi.erreur)
            return redirect('app_reglages')
        if 'oublier_mot_de_passe' in request.POST:
            reglages.email_mot_de_passe = ''
            reglages.save(update_fields=['email_mot_de_passe'])
            messages.success(request, "Mot de passe d'envoi effacé : plus aucun e-mail ne partira.")
            return redirect('app_reglages')
        if 'enregistrer_sauvegarde' in request.POST:
            form_sauvegarde = ReglagesSauvegardeForm(request.POST, instance=reglages)
            if form_sauvegarde.is_valid():
                form_sauvegarde.save()
                messages.success(request, "Réglages de sauvegarde enregistrés.")
                return redirect('app_reglages')

    return render(request, 'app/reglages.html', {
        'url_connecteur': oauth.url_mcp(request),
        'connexions': JetonOAuth.objects.select_related('client', 'utilisateur'),
        'archives_disponibles': archives.disponibles(),
        'immeubles': Immeuble.objects.order_by('nom'),
        'reglages': reglages,
        'form_sauvegarde': form_sauvegarde,
        'sauvegardes_disponibles': sauvegardes.disponible(),
        'sauvegardes': sauvegardes.lister()[:60],
        'alerte_sauvegarde': sauvegardes.alerte(reglages),
        'form_email': form_email,
        'email_configure': envois.configure(reglages),
        'cle_secrete_publique': envois.cle_secrete_publique(),
        'envois': EnvoiEmail.objects.select_related('bail__local__immeuble')[:15],
        'quittances_auto': [
            {'bail': b, 'prochain': envois.prochaine_quittance(b, reglages)}
            for b in Bail.objects.filter(quittance_auto=True, actif=True).select_related('local__immeuble')
        ],
    })


@login_required
def sauvegarde_fichier_view(request, nom):
    """Télécharger une sauvegarde (elle contient toute la base : connexion exigée)."""
    from django.http import FileResponse
    from core import sauvegardes

    try:
        chemin = sauvegardes.fichier(nom)
    except sauvegardes.ErreurSauvegarde:
        raise Http404("Sauvegarde introuvable")
    return FileResponse(open(chemin, 'rb'), as_attachment=True, filename=chemin.name,
                        content_type='application/gzip')


# ─── Factures reçues (envoyées depuis le téléphone, classées par Claude) ────

@login_required
def factures_view(request):
    """Page Factures : envoyer une photo ou un PDF, voir ce qui attend Claude."""
    from core import pieces
    from core.models import Fournisseur, PieceRecue, fichier_encore_utilise

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'envoyer':
            fichiers = request.FILES.getlist('fichiers')
            if not fichiers:
                messages.error(request, "Aucun fichier reçu.")
            recues = 0
            for fichier in fichiers:
                try:
                    piece, deja = pieces.enregistrer_piece(fichier, request.POST.get('note', ''))
                except pieces.ErreurPiece as e:
                    messages.error(request, str(e))
                    continue
                if deja:
                    messages.warning(request, (
                        f"« {fichier.name} » a déjà été envoyée le "
                        f"{timezone.localtime(deja.recue_le):%d/%m/%Y} ({deja.get_statut_display().lower()}) : "
                        "pas de doublon."))
                else:
                    recues += 1
            if recues:
                messages.success(request, (
                    f"{recues} facture(s) reçue(s). Demandez maintenant à Claude : « Traite mes factures »."))
            return redirect('app_factures')

        piece = get_object_or_404(PieceRecue, pk=request.POST.get('piece') or 0)
        if action == 'supprimer' and piece.statut != 'TRAITEE':
            nom = piece.fichier.name
            piece.delete()
            if not fichier_encore_utilise(nom):
                piece.fichier.storage.delete(nom)
            messages.success(request, f"« {piece.nom_origine} » supprimée.")
        elif action == 'remettre' and piece.statut == 'IGNOREE':
            piece.statut, piece.traitee_le, piece.resultat = 'A_TRAITER', None, ''
            piece.save(update_fields=['statut', 'traitee_le', 'resultat'])
            messages.success(request, f"« {piece.nom_origine} » est de nouveau à traiter.")
        return redirect('app_factures')

    return render(request, 'app/factures.html', {
        'a_traiter': PieceRecue.objects.filter(statut='A_TRAITER').order_by('recue_le'),
        'traitees': PieceRecue.objects.filter(statut='TRAITEE').select_related(
            'immeuble', 'depense', 'charge_fiscale').order_by('-traitee_le')[:20],
        'ignorees': PieceRecue.objects.filter(statut='IGNOREE').order_by('-traitee_le')[:20],
        'fournisseurs': Fournisseur.objects.select_related('immeuble', 'cle_repartition'),
        'types_acceptes': ','.join(pieces.EXTENSIONS_ACCEPTEES),
    })


@login_required
def piece_miniature_view(request, pk):
    """Petite image d'une pièce reçue (photo ou première page du PDF)."""
    from core import pieces
    from core.models import PieceRecue

    piece = get_object_or_404(PieceRecue, pk=pk)
    if piece.est_texte:
        raise Http404("Pas de miniature pour un relevé CSV")
    try:
        image = pieces.miniature(piece)
    except Exception:
        logger.warning("Miniature impossible pour la pièce %s", pk, exc_info=True)
        raise Http404("Miniature indisponible")
    reponse = HttpResponse(image, content_type='image/jpeg')
    reponse['Cache-Control'] = 'private, max-age=86400'
    return reponse


@login_required
def point_comptable_zip_view(request, jeton):
    """ZIP des justificatifs d'un trimestre (lien donné par Claude, valable 7 jours)."""
    from core import comptable
    from core.models import Reglages

    try:
        annee, trimestre = comptable.depuis_jeton(jeton)
    except comptable.ErreurComptable:
        raise Http404("Lien invalide ou expiré")
    contenu = comptable.fichier_zip(annee, trimestre, Reglages.charger().email_nom_expediteur)
    reponse = HttpResponse(contenu, content_type='application/zip')
    reponse['Content-Disposition'] = _disposition('attachment', f"Point comptable {annee}-T{trimestre}.zip")
    return reponse
