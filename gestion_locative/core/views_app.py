import hashlib
import logging
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.db import transaction
from django.shortcuts import render, redirect, get_object_or_404, resolve_url
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from django import forms as django_forms
from django.http import HttpResponse, Http404

from core.models import (
    Immeuble, Local, Bail, Occupant,
    Regularisation, EstimationValeur, CreditImmobilier,
    CleRepartition, QuotePart, Depense, Consommation, Ajustement,
)
from core.forms import (
    DepenseQuickForm, ImmeubleForm, LocalForm, BailForm,
    BailTarificationForm, OccupantForm, EstimationValeurForm,
    CreditImmobilierForm, DepenseForm, CleRepartitionForm,
    QuotePartForm, ConsommationForm, RegularisationForm, AjustementForm,
)
from core.patrimoine_calculators import (
    PatrimoineCalculator, RentabiliteCalculator, RatiosCalculator,
    FiscaliteCalculator, CreditGenerator,
)

from core.views import generer_periodes_disponibles

logger = logging.getLogger(__name__)

# Hypothese de revalorisation du patrimoine utilisee par la projection a 10 ans.
# Affichee telle quelle sur le graphique : ce n'est pas une donnee mesuree.
TAUX_REVALORISATION_ANNUEL = Decimal('1.02')


# Onglets existants : toute autre valeur dans l'adresse renvoie une page 404
# (et non une erreur 500 « gabarit introuvable »).
ONGLETS_IMMEUBLE = ('general', 'locaux', 'finances', 'consommations', 'estimations')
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
        form = DepenseQuickForm(request.POST)
        if form.is_valid():
            depense = form.save()
            messages.success(request, f'Depense "{depense.libelle}" enregistree ({depense.montant} \u20ac).')
            return redirect('app_dashboard')
    else:
        form = DepenseQuickForm(initial={'date': timezone.localdate()})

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
    }

    return render(request, 'app/immeubles/detail.html', context)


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
    elif tab == 'finances':
        context['credits'] = immeuble.credits.all()
        context['charges_annuelles'] = RentabiliteCalculator.get_charges_annuelles(immeuble, annee)
        context['interets_annuels'] = RentabiliteCalculator.get_interets_annuels(immeuble, annee)
        context['depenses'] = immeuble.depenses.order_by('-date')[:20]
        context['cles'] = immeuble.cles_repartition.prefetch_related('quote_parts')
    elif tab == 'consommations':
        context['consommations'] = Consommation.objects.filter(
            local__immeuble=immeuble,
        ).select_related('local', 'cle_repartition').order_by('-date_releve')[:30]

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
        context['locataire'] = bail.occupants.filter(role='LOCATAIRE').first()
    elif tab == 'occupants':
        context['locataires'] = bail.occupants.filter(role='LOCATAIRE')
        context['garants'] = bail.occupants.filter(role='GARANT')
    elif tab == 'regularisations':
        context['regularisations'] = bail.regularisations.all()
        context['ajustements'] = bail.ajustements.all()
    elif tab == 'documents':
        context['periodes_disponibles'] = generer_periodes_disponibles(bail)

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
                      parent=None, initial=None, form_kwargs=None, redirection=None):
    """Affiche puis traite un formulaire de creation / modification dans la modale HTMX.

    Args:
        parent: tuple (nom_du_champ, objet) — le parent vient de l'adresse de la
            page et ne peut pas etre change depuis le formulaire (voir _parent_fixe).
        initial: valeurs pre-remplies a la creation.
        form_kwargs: arguments propres au formulaire (ex : immeuble=... pour
            limiter les listes deroulantes).
        redirection: fonction objet -> URL a ouvrir apres l'enregistrement
            (par defaut : rechargement de la page courante).
    """
    initial = dict(initial or {})
    if parent and instance is None:
        initial[parent[0]] = parent[1]
    form = form_class(
        request.POST if request.method == 'POST' else None,
        instance=instance, initial=initial, **(form_kwargs or {}),
    )
    if parent:
        _parent_fixe(form, parent[0])

    if request.method == 'POST' and form.is_valid():
        objet = form.save()
        return _modal_success(redirect_url=redirection(objet) if redirection else None)
    return _modal_form_response(request, form, titre, action_url)


def _suppression_modal(request, objet, action_url, redirection=None):
    """Confirmation puis suppression d'un objet (modale HTMX)."""
    if request.method == 'POST':
        objet.delete()
        return _modal_success(redirect_url=redirection)
    return render(request, 'app/_modal_confirm_delete.html', {
        'object': objet,
        'delete_action': action_url,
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
    return _suppression_modal(request, immeuble, f'/app/immeubles/{pk}/supprimer/', redirection='/app/')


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
    return _formulaire_modal(
        request, DepenseForm, f'Nouvelle depense - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/depenses/creer/',
        parent=('immeuble', immeuble), initial={'date': timezone.localdate()},
        form_kwargs={'immeuble': immeuble},
    )


@login_required
def depense_edit_view(request, pk):
    """Modifier une depense (modal HTMX)."""
    depense = get_object_or_404(Depense, pk=pk)
    return _formulaire_modal(
        request, DepenseForm, 'Modifier depense', f'/app/depenses/{pk}/modifier/',
        instance=depense, parent=('immeuble', depense.immeuble),
        form_kwargs={'immeuble': depense.immeuble},
    )


@login_required
def depense_delete_view(request, pk):
    """Supprimer une depense (modal HTMX)."""
    depense = get_object_or_404(Depense, pk=pk)
    return _suppression_modal(request, depense, f'/app/depenses/{pk}/supprimer/')


# ─── CRUD CleRepartition ──────────────────────────────────────────────────

@login_required
def cle_create_view(request, immeuble_pk):
    """Creer une cle de repartition pour un immeuble (modal HTMX)."""
    immeuble = get_object_or_404(Immeuble, pk=immeuble_pk)
    return _formulaire_modal(
        request, CleRepartitionForm, f'Nouvelle cle - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/cles/creer/', parent=('immeuble', immeuble),
    )


@login_required
def cle_edit_view(request, pk):
    """Modifier une cle de repartition (modal HTMX)."""
    cle = get_object_or_404(CleRepartition, pk=pk)
    return _formulaire_modal(
        request, CleRepartitionForm, f'Modifier {cle.nom}', f'/app/cles/{pk}/modifier/',
        instance=cle, parent=('immeuble', cle.immeuble),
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
    return _formulaire_modal(
        request, ConsommationForm, f'Nouveau releve - {immeuble.nom}',
        f'/app/immeubles/{immeuble_pk}/consommations/creer/',
        form_kwargs={'immeuble': immeuble},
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
        Immeuble.objects.prefetch_related('credits__echeances', 'charges_fiscales'),
        pk=pk,
    )

    annee = annee_demandee(request, timezone.localdate().year - 1)
    bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)

    # Detail credits
    date_debut = date(annee, 1, 1)
    date_fin = date(annee, 12, 31)
    credits_details = []
    for credit in immeuble.credits.all():
        echeances_annee = credit.echeances.filter(
            date_echeance__gte=date_debut, date_echeance__lte=date_fin,
        )
        interets = sum(float(e.interets) for e in echeances_annee)
        assurance = sum(float(e.assurance) for e in echeances_annee)
        credits_details.append({
            'banque': credit.nom_banque,
            'nb_echeances': echeances_annee.count(),
            'interets': interets,
            'assurance': assurance,
            'total': interets + assurance,
        })

    total_interets = sum(c['interets'] for c in credits_details)
    total_assurance = sum(c['assurance'] for c in credits_details)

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
        'charges_par_type': charges_par_type,
        'annees_disponibles': annees_disponibles,
    }

    return render(request, 'app/patrimoine/bilan_fiscal.html', context)
