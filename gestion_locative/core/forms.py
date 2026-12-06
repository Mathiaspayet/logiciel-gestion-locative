from pathlib import Path

from django import forms
from django.contrib.auth.forms import PasswordChangeForm
from core.models import (
    Proprietaire, Immeuble, Local, Bail, BailTarification, Occupant,
    Depense, CleRepartition, QuotePart, EstimationValeur,
    CreditImmobilier, Consommation, Regularisation, Ajustement,
    ChargeFiscale, Amortissement, VacanceLocative, Reglages, ReleveCopropriete,
    RecalageCredit, InteretsReelsCredit,
)

# Classes CSS communes
INPUT_CLASS = 'w-full px-3 py-2.5 border border-gray-300 rounded-lg text-sm focus:ring-2 focus:ring-blue-500 focus:border-blue-500 outline-none'
INPUT_CLASS_MOBILE = 'w-full px-3 py-3 border border-gray-300 rounded-lg text-base focus:ring-2 focus:ring-blue-500 focus:border-blue-500 outline-none'

# Justificatifs acceptes : documents et photos. Refuser le reste (HTML, scripts...)
# evite qu'un fichier depose puisse s'executer dans le navigateur a l'ouverture.
EXTENSIONS_JUSTIFICATIF = ('.pdf', '.jpg', '.jpeg', '.png')
TAILLE_MAX_JUSTIFICATIF = 10 * 1024 * 1024  # 10 Mo


def _dates_au_format_iso(form):
    """Les champs <input type="date"> n'acceptent que le format AAAA-MM-JJ.

    Sans cela, Django ecrit la date a la francaise (JJ/MM/AAAA) : le navigateur
    affiche alors un champ vide, et refuse d'envoyer le formulaire tant que la
    date n'est pas ressaisie (modification d'un bail, d'un credit...).
    """
    for field in form.fields.values():
        widget = field.widget
        if isinstance(widget, forms.DateInput) and widget.input_type == 'date':
            widget.format = '%Y-%m-%d'


def _apply_css(form_class):
    """Applique les classes CSS Tailwind a tous les widgets d'un formulaire."""
    original_init = form_class.__init__

    def new_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        _dates_au_format_iso(self)
        for field in self.fields.values():
            existing = field.widget.attrs.get('class', '')
            if not existing:
                field.widget.attrs['class'] = INPUT_CLASS

    form_class.__init__ = new_init
    return form_class


# ─── Depense ──────────────────────────────────────────────────────────────────

class DepenseQuickForm(forms.Form):
    """Saisie rapide d'une facture (mobile) : à répartir, non récupérable, ou les deux.

    - REPARTIR : dépense répartie entre les locataires par sa clé (régularisations) ;
    - NON_RECUPERABLE : charge payée par le propriétaire (bilan fiscal, comptable) ;
    - MIXTE : une partie à répartir (montant_a_repartir), le reste non récupérable
      (ex. taxe foncière : la part ordures ménagères se répartit, le reste non).
    """
    NATURES = [
        ('REPARTIR', "À répartir entre les locataires"),
        ('NON_RECUPERABLE', "Non récupérable (payée par le propriétaire)"),
        ('MIXTE', "Les deux (une partie à répartir, le reste non récupérable)"),
    ]
    nature = forms.ChoiceField(choices=NATURES, required=False, widget=forms.RadioSelect, initial='REPARTIR')
    montant = forms.DecimalField(max_digits=10, decimal_places=2, min_value=0, label="Montant TTC")
    libelle = forms.CharField(max_length=200, label="Description")
    immeuble = forms.ModelChoiceField(queryset=Immeuble.objects.all(), label="Bien")
    date = forms.DateField(label="Date de la facture")
    cle_repartition = forms.ModelChoiceField(queryset=CleRepartition.objects.all(), required=False,
                                             empty_label="-- Aucune --", label="Clé de répartition")
    date_debut = forms.DateField(required=False, label="Début période")
    date_fin = forms.DateField(required=False, label="Fin période")
    montant_a_repartir = forms.DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False,
                                            label="Dont à répartir")
    montant_tva = forms.DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False,
                                     label="Dont TVA (de la part à répartir)")
    est_une_taxe = forms.BooleanField(required=False, label="C'est une taxe (taxe foncière, ordures ménagères...)")
    type_charge = forms.ChoiceField(choices=[('', '-- Choisir --')] + ChargeFiscale.TYPE_CHARGE_CHOICES,
                                    required=False, label="Type de charge non récupérable")
    justificatif = forms.FileField(required=False, label="Facture (photo ou PDF)",
                                   widget=forms.ClearableFileInput(attrs={'accept': ','.join(EXTENSIONS_JUSTIFICATIF)}))
    payee_compte_perso = forms.BooleanField(required=False, label="Payée depuis le compte personnel")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nom, champ in self.fields.items():
            if nom in ('nature', 'payee_compte_perso', 'est_une_taxe'):
                continue
            if isinstance(champ, forms.DateField):
                champ.widget = forms.DateInput(attrs={'type': 'date'})
            if isinstance(champ, forms.DecimalField):
                champ.widget.attrs.update({'step': '0.01', 'inputmode': 'decimal', 'placeholder': '0,00'})
            champ.widget.attrs.setdefault('class', INPUT_CLASS_MOBILE)
        self.fields['libelle'].widget.attrs['placeholder'] = 'Ex: Facture EDF'
        _dates_au_format_iso(self)

    def clean_justificatif(self):
        return verifier_justificatif(self.cleaned_data.get('justificatif'))

    def clean(self):
        donnees = super().clean()
        nature = donnees.get('nature') or 'REPARTIR'
        donnees['nature'] = nature
        montant = donnees.get('montant')
        if nature in ('NON_RECUPERABLE', 'MIXTE') and not donnees.get('type_charge'):
            self.add_error('type_charge', "Choisir le type de la charge non récupérable.")
        if nature == 'MIXTE':
            part = donnees.get('montant_a_repartir')
            if part is None:
                self.add_error('montant_a_repartir', "Indiquer la part à répartir entre les locataires.")
            elif montant is not None and not 0 < part < montant:
                self.add_error('montant_a_repartir', "La part à répartir doit être comprise entre 0 et le montant total.")
        cle, immeuble = donnees.get('cle_repartition'), donnees.get('immeuble')
        if cle and immeuble and cle.immeuble_id != immeuble.pk:
            self.add_error('cle_repartition', "Cette clé de répartition appartient à un autre immeuble.")
        if nature in ('REPARTIR', 'MIXTE') and not donnees.get('cle_repartition'):
            self.add_error('cle_repartition', "Choisir la clé de répartition (sinon la dépense ne serait "
                                              "comptée dans aucune régularisation).")
        return donnees

    def enregistrer(self):
        """Crée la dépense et/ou la charge non récupérable. Returns: (depense, charge)."""
        from django.db import transaction

        d = self.cleaned_data
        nature, montant = d['nature'], d['montant']
        a_repartir = {'REPARTIR': montant, 'MIXTE': d.get('montant_a_repartir'), 'NON_RECUPERABLE': None}[nature]
        non_recuperable = {'REPARTIR': None, 'MIXTE': montant - (d.get('montant_a_repartir') or 0),
                           'NON_RECUPERABLE': montant}[nature]
        depense = charge = None
        with transaction.atomic():
            if a_repartir is not None:
                depense = Depense(immeuble=d['immeuble'], cle_repartition=d['cle_repartition'], date=d['date'],
                                  libelle=d['libelle'], montant=a_repartir, date_debut=d.get('date_debut'),
                                  date_fin=d.get('date_fin'), payee_compte_perso=d['payee_compte_perso'],
                                  montant_tva=d.get('montant_tva'), est_une_taxe=d.get('est_une_taxe', False))
                if d.get('justificatif'):
                    depense.justificatif = d['justificatif']
                depense.full_clean()
                depense.save()
            if non_recuperable is not None:
                charge = ChargeFiscale(immeuble=d['immeuble'], type_charge=d['type_charge'], date_facture=d['date'],
                                       annee=d['date'].year, montant=non_recuperable, libelle=d['libelle'],
                                       payee_compte_perso=d['payee_compte_perso'])
                if depense is not None and depense.justificatif:
                    charge.justificatif.name = depense.justificatif.name  # même fichier, partagé
                elif d.get('justificatif'):
                    charge.justificatif = d['justificatif']
                charge.full_clean()
                charge.save()
        return depense, charge


# ─── Immeuble ─────────────────────────────────────────────────────────────────

@_apply_css
class ImmeubleForm(forms.ModelForm):
    class Meta:
        model = Immeuble
        fields = [
            'nom', 'proprietaire', 'adresse', 'ville', 'code_postal',
            'regime_fiscal', 'prix_achat', 'date_achat', 'frais_notaire', 'frais_agence',
            'dossier_archives',
        ]
        widgets = {
            'adresse': forms.Textarea(attrs={'rows': 2}),
            'date_achat': forms.DateInput(attrs={'type': 'date'}),
            'prix_achat': forms.NumberInput(attrs={'step': '0.01'}),
            'frais_notaire': forms.NumberInput(attrs={'step': '0.01'}),
            'frais_agence': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['proprietaire'].required = False
        self.fields['prix_achat'].required = False
        self.fields['date_achat'].required = False
        self.fields['frais_notaire'].required = False
        self.fields['frais_agence'].required = False
        self.fields['dossier_archives'].widget.attrs['placeholder'] = 'ex. Bien A/Gestion locative'
        self.fields['dossier_archives'].help_text = (
            "Dossier où l'application (et Claude) peut ranger les documents de ce bien : chemin à "
            "partir du dossier partagé des archives, ou chemin complet copié depuis le NAS ou Windows. "
            "Vide : aucune écriture."
        )

    def clean_dossier_archives(self):
        """Même contrôle que le connecteur Claude : dossier existant, dans les archives."""
        from core import archives
        valeur = self.cleaned_data.get('dossier_archives', '').strip()
        if not valeur:
            return ''
        try:
            return archives.verifier_dossier_ecriture(valeur)
        except archives.ErreurArchives as erreur:
            raise forms.ValidationError(str(erreur))


# ─── Local ────────────────────────────────────────────────────────────────────

@_apply_css
class LocalForm(forms.ModelForm):
    class Meta:
        model = Local
        fields = ['immeuble', 'numero_porte', 'type_local', 'etage', 'surface_m2']
        widgets = {
            'surface_m2': forms.NumberInput(attrs={'step': '0.01'}),
        }


# ─── Bail ─────────────────────────────────────────────────────────────────────

@_apply_css
class BailForm(forms.ModelForm):
    class Meta:
        model = Bail
        fields = [
            'local', 'date_debut', 'date_fin', 'type_charges', 'frequence_paiement',
            'depot_garantie', 'actif', 'soumis_tva', 'taux_tva', 'quittance_auto',
        ]
        widgets = {
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'depot_garantie': forms.NumberInput(attrs={'step': '0.01'}),
            'taux_tva': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['date_fin'].required = False


# ─── BailTarification ────────────────────────────────────────────────────────

@_apply_css
class BailTarificationForm(forms.ModelForm):
    class Meta:
        model = BailTarification
        fields = [
            'bail', 'date_debut', 'date_fin', 'loyer_hc', 'charges', 'taxes',
            'indice_reference', 'trimestre_reference', 'reason', 'notes',
        ]
        widgets = {
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'loyer_hc': forms.NumberInput(attrs={'step': '0.01'}),
            'charges': forms.NumberInput(attrs={'step': '0.01'}),
            'taxes': forms.NumberInput(attrs={'step': '0.01'}),
            'indice_reference': forms.NumberInput(attrs={'step': '0.01'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['date_fin'].required = False
        self.fields['indice_reference'].required = False
        self.fields['trimestre_reference'].required = False
        self.fields['reason'].required = False
        self.fields['notes'].required = False


# ─── Occupant ─────────────────────────────────────────────────────────────────

@_apply_css
class OccupantForm(forms.ModelForm):
    class Meta:
        model = Occupant
        fields = ['bail', 'nom', 'prenom', 'email', 'telephone', 'role']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email'].required = False
        self.fields['telephone'].required = False


# ─── EstimationValeur ─────────────────────────────────────────────────────────

@_apply_css
class EstimationValeurForm(forms.ModelForm):
    class Meta:
        model = EstimationValeur
        fields = ['immeuble', 'date_estimation', 'valeur_estimee', 'source', 'notes']
        widgets = {
            'date_estimation': forms.DateInput(attrs={'type': 'date'}),
            'valeur_estimee': forms.NumberInput(attrs={'step': '0.01'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['notes'].required = False


# ─── CreditImmobilier ───────────────────────────────────────────────────────

@_apply_css
class CreditImmobilierForm(forms.ModelForm):
    class Meta:
        model = CreditImmobilier
        fields = [
            'immeuble', 'nom_banque', 'numero_pret', 'capital_emprunte',
            'taux_interet', 'duree_mois', 'date_debut', 'type_credit',
            'assurance_mensuelle', 'mensualite_imposee',
        ]
        widgets = {
            'capital_emprunte': forms.NumberInput(attrs={'step': '0.01'}),
            'taux_interet': forms.NumberInput(attrs={'step': '0.001'}),
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'assurance_mensuelle': forms.NumberInput(attrs={'step': '0.01'}),
            'mensualite_imposee': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['numero_pret'].required = False
        self.fields['assurance_mensuelle'].required = False


@_apply_css
class RecalageCreditForm(forms.ModelForm):
    """Chiffres réels de la banque à une échéance (l'échéancier est recalculé ensuite)."""
    class Meta:
        model = RecalageCredit
        fields = ['credit', 'date', 'capital_restant_du_reel', 'mensualite_hors_assurance', 'source']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'capital_restant_du_reel': forms.NumberInput(attrs={'step': '0.01'}),
            'mensualite_hors_assurance': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _dates_au_format_iso(self)


@_apply_css
class InteretsReelsCreditForm(forms.ModelForm):
    """Intérêts d'une année d'après l'attestation fiscale de la banque."""
    class Meta:
        model = InteretsReelsCredit
        fields = ['credit', 'annee', 'montant', 'source']
        widgets = {'montant': forms.NumberInput(attrs={'step': '0.01'})}


# ─── Depense (CRUD complet) ─────────────────────────────────────────────────

@_apply_css
class DepenseForm(forms.ModelForm):
    class Meta:
        model = Depense
        fields = ['immeuble', 'libelle', 'montant', 'montant_tva', 'date', 'cle_repartition', 'date_debut',
                  'date_fin', 'volume_m3', 'est_une_taxe', 'justificatif', 'payee_compte_perso']
        widgets = {
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
            'montant_tva': forms.NumberInput(attrs={'step': '0.01'}),
            'volume_m3': forms.NumberInput(attrs={'step': '0.01'}),
            'date': forms.DateInput(attrs={'type': 'date'}),
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'justificatif': forms.ClearableFileInput(attrs={'accept': ','.join(EXTENSIONS_JUSTIFICATIF)}),
        }

    def clean_justificatif(self):
        return verifier_justificatif(self.cleaned_data.get('justificatif'))

    def __init__(self, *args, **kwargs):
        immeuble = kwargs.pop('immeuble', None)
        super().__init__(*args, **kwargs)
        self.fields['cle_repartition'].required = False
        self.fields['cle_repartition'].empty_label = "-- Aucune --"
        self.fields['date_debut'].required = False
        self.fields['date_fin'].required = False
        self.fields['justificatif'].help_text = "PDF, JPG ou PNG, 10 Mo maximum."
        if immeuble:
            self.fields['cle_repartition'].queryset = CleRepartition.objects.filter(immeuble=immeuble)


# ─── CleRepartition ─────────────────────────────────────────────────────────

@_apply_css
class CleRepartitionForm(forms.ModelForm):
    class Meta:
        model = CleRepartition
        fields = ['immeuble', 'nom', 'mode_repartition', 'prix_unitaire', 'local_du_reste']
        widgets = {
            'prix_unitaire': forms.NumberInput(attrs={'step': '0.0001'}),
        }

    def __init__(self, *args, **kwargs):
        immeuble = kwargs.pop('immeuble', None)
        super().__init__(*args, **kwargs)
        self.fields['prix_unitaire'].required = False
        self.fields['local_du_reste'].required = False
        self.fields['local_du_reste'].empty_label = "-- Aucun --"
        immeuble = immeuble or (self.instance.immeuble if self.instance.immeuble_id else None)
        self.fields['local_du_reste'].queryset = (
            Local.objects.filter(immeuble=immeuble) if immeuble else Local.objects.none())


# ─── QuotePart ───────────────────────────────────────────────────────────────

@_apply_css
class QuotePartForm(forms.ModelForm):
    class Meta:
        model = QuotePart
        fields = ['cle', 'local', 'valeur']
        widgets = {
            'valeur': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        cle = kwargs.pop('cle', None)
        super().__init__(*args, **kwargs)
        if cle:
            self.fields['local'].queryset = Local.objects.filter(immeuble=cle.immeuble)


# ─── Consommation ────────────────────────────────────────────────────────────

@_apply_css
class ConsommationForm(forms.ModelForm):
    class Meta:
        model = Consommation
        fields = ['local', 'cle_repartition', 'date_debut', 'date_releve', 'index_debut', 'index_fin']
        widgets = {
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_releve': forms.DateInput(attrs={'type': 'date'}),
            'index_debut': forms.NumberInput(attrs={'step': '0.01'}),
            'index_fin': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        immeuble = kwargs.pop('immeuble', None)
        super().__init__(*args, **kwargs)
        self.fields['date_debut'].required = False
        if immeuble:
            self.fields['local'].queryset = Local.objects.filter(immeuble=immeuble)
            self.fields['cle_repartition'].queryset = CleRepartition.objects.filter(
                immeuble=immeuble, mode_repartition='CONSOMMATION',
            )


# ─── Regularisation ──────────────────────────────────────────────────────────

@_apply_css
class RegularisationForm(forms.ModelForm):
    class Meta:
        model = Regularisation
        fields = [
            'bail', 'date_debut', 'date_fin', 'montant_reel',
            'montant_provisions', 'solde', 'montant_tva', 'payee', 'date_paiement', 'notes',
        ]
        widgets = {
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'montant_reel': forms.NumberInput(attrs={'step': '0.01'}),
            'montant_provisions': forms.NumberInput(attrs={'step': '0.01'}),
            'solde': forms.NumberInput(attrs={'step': '0.01'}),
            'date_paiement': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['date_paiement'].required = False
        self.fields['notes'].required = False


# ─── Ajustement ──────────────────────────────────────────────────────────────

@_apply_css
class AjustementForm(forms.ModelForm):
    class Meta:
        model = Ajustement
        fields = ['bail', 'date', 'libelle', 'montant']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
        }


# ─── Proprietaire ────────────────────────────────────────────────────────────

@_apply_css
class ProprietaireForm(forms.ModelForm):
    class Meta:
        model = Proprietaire
        fields = ['nom', 'type_proprietaire', 'adresse', 'code_postal', 'ville', 'suivi_comptable']
        widgets = {
            'adresse': forms.Textarea(attrs={'rows': 2}),
        }


# ─── Relevé de copropriété ───────────────────────────────────────────────────

@_apply_css
class ReleveCoproprieteForm(forms.ModelForm):
    """Une ligne du compte du syndic : appel de provisions, appel de travaux ou solde d'exercice."""

    class Meta:
        model = ReleveCopropriete
        fields = ['immeuble', 'nature', 'date', 'date_debut', 'date_fin', 'montant', 'part_locative',
                  'fonds_travaux', 'locatif_reel_exercice', 'cle_repartition', 'libelle', 'justificatif']
        widgets = {
            'date': forms.DateInput(attrs={'type': 'date'}),
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
            'part_locative': forms.NumberInput(attrs={'step': '0.01'}),
            'fonds_travaux': forms.NumberInput(attrs={'step': '0.01'}),
            'locatif_reel_exercice': forms.NumberInput(attrs={'step': '0.01'}),
            'justificatif': forms.ClearableFileInput(attrs={'accept': ','.join(EXTENSIONS_JUSTIFICATIF)}),
        }

    def __init__(self, *args, **kwargs):
        self.immeuble_fixe = kwargs.pop('immeuble', None)
        super().__init__(*args, **kwargs)
        for nom in ('part_locative', 'fonds_travaux', 'cle_repartition', 'libelle', 'justificatif'):
            self.fields[nom].required = False
        self.fields['cle_repartition'].empty_label = "-- Automatique --"
        self.fields['justificatif'].help_text = "PDF, JPG ou PNG, 10 Mo maximum."
        immeuble = self.immeuble_fixe or (self.instance.immeuble if self.instance.immeuble_id else None)
        self.fields['cle_repartition'].queryset = (
            CleRepartition.objects.filter(immeuble=immeuble) if immeuble else CleRepartition.objects.none())

    def clean_justificatif(self):
        return verifier_justificatif(self.cleaned_data.get('justificatif'))

    def clean(self):
        from core import copropriete

        donnees = super().clean()
        for nom in ('part_locative', 'fonds_travaux'):
            if donnees.get(nom) is None:
                donnees[nom] = 0
        if donnees.get('nature') == 'SOLDE':
            donnees['part_locative'] = 0  # calculée : total locatif réel - parts locatives des appels
        immeuble = self.immeuble_fixe or donnees.get('immeuble')
        locatif = donnees.get('part_locative') or donnees.get('nature') == 'SOLDE'
        if (locatif and not donnees.get('cle_repartition') and immeuble
                and copropriete.cle_par_defaut(immeuble, creer=False) is None and immeuble.locaux.count() != 1):
            self.add_error('cle_repartition',
                           "Ce bien a plusieurs locaux : choisir la clé qui répartit la part locative.")
        return donnees


# ─── ChargeFiscale ───────────────────────────────────────────────────────────

@_apply_css
class ChargeFiscaleForm(forms.ModelForm):
    class Meta:
        model = ChargeFiscale
        fields = ['immeuble', 'type_charge', 'date_facture', 'annee', 'montant', 'libelle', 'justificatif',
                  'payee_compte_perso']
        widgets = {
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
            'date_facture': forms.DateInput(attrs={'type': 'date'}),
            'justificatif': forms.ClearableFileInput(
                attrs={'accept': ','.join(EXTENSIONS_JUSTIFICATIF)}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['libelle'].required = False
        self.fields['date_facture'].required = True
        self.fields['annee'].required = False
        self.fields['justificatif'].required = False
        self.fields['justificatif'].help_text = "PDF, JPG ou PNG, 10 Mo maximum."

    def clean(self):
        donnees = super().clean()
        if not donnees.get('annee') and donnees.get('date_facture'):
            donnees['annee'] = donnees['date_facture'].year
        return donnees

    def clean_justificatif(self):
        return verifier_justificatif(self.cleaned_data.get('justificatif'))


def verifier_justificatif(fichier):
    """Nouveau fichier envoye : on verifie son type et sa taille."""
    if fichier and hasattr(fichier, 'content_type'):
        if Path(fichier.name).suffix.lower() not in EXTENSIONS_JUSTIFICATIF:
            raise forms.ValidationError("Format refuse : PDF, JPG ou PNG uniquement.")
        if fichier.size > TAILLE_MAX_JUSTIFICATIF:
            raise forms.ValidationError("Fichier trop lourd (10 Mo maximum).")
    return fichier


# ─── Amortissement ───────────────────────────────────────────────────────────

@_apply_css
class AmortissementForm(forms.ModelForm):
    duree_amortissement = forms.IntegerField(
        min_value=1, label="Durée d'amortissement (années)",
    )

    class Meta:
        model = Amortissement
        fields = ['immeuble', 'type_bien', 'libelle', 'valeur_origine',
                  'date_mise_service', 'duree_amortissement']
        widgets = {
            'valeur_origine': forms.NumberInput(attrs={'step': '0.01'}),
            'date_mise_service': forms.DateInput(attrs={'type': 'date'}),
        }


# ─── VacanceLocative ─────────────────────────────────────────────────────────

@_apply_css
class VacanceLocativeForm(forms.ModelForm):
    class Meta:
        model = VacanceLocative
        fields = ['local', 'date_debut', 'date_fin', 'motif', 'notes']
        widgets = {
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'type': 'date'}),
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        immeuble = kwargs.pop('immeuble', None)
        super().__init__(*args, **kwargs)
        self.fields['date_fin'].required = False
        self.fields['date_fin'].help_text = "Laisser vide si le local est encore vacant."
        self.fields['notes'].required = False
        if immeuble:
            self.fields['local'].queryset = Local.objects.filter(immeuble=immeuble)
            # Un seul local dans l'immeuble : pas la peine de le faire choisir.
            if not self.instance.pk and self.fields['local'].queryset.count() == 1:
                self.initial.setdefault('local', self.fields['local'].queryset.first().pk)


# ─── Mot de passe ────────────────────────────────────────────────────────────

@_apply_css
class MotDePasseForm(PasswordChangeForm):
    """Changement de mot de passe (regles de settings.AUTH_PASSWORD_VALIDATORS)."""


# ─── Réglages : sauvegardes ──────────────────────────────────────────────────

@_apply_css
class ReglagesSauvegardeForm(forms.ModelForm):
    class Meta:
        model = Reglages
        fields = ['sauvegarde_active', 'sauvegarde_heure', 'sauvegarde_nombre_a_garder', 'sauvegarde_allegee']
        widgets = {
            'sauvegarde_heure': forms.TimeInput(attrs={'type': 'time'}, format='%H:%M'),
            'sauvegarde_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
            'sauvegarde_allegee': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
        }



@_apply_css
class ReglagesEmailForm(forms.ModelForm):
    """Envoi d'e-mails depuis Gmail : adresse, mot de passe d'application (chiffré), quittances, rappels."""
    mot_de_passe = forms.CharField(
        required=False, label="Mot de passe d'application",
        widget=forms.PasswordInput(render_value=False, attrs={'autocomplete': 'new-password'}),
        help_text="16 lettres données par Google. Laisser vide pour garder celui enregistré.",
    )

    class Meta:
        model = Reglages
        fields = ['email_adresse', 'email_nom_expediteur', 'email_serveur', 'email_port', 'envois_heure',
                  'quittances_jour', 'quittances_copie', 'quittances_archiver', 'quittances_message',
                  'rappels_actifs', 'rappels_jour', 'comptable_email', 'comptable_nom']
        widgets = {
            'envois_heure': forms.TimeInput(attrs={'type': 'time'}, format='%H:%M'),
            'quittances_message': forms.Textarea(attrs={'rows': 7}),
            'quittances_copie': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
            'quittances_archiver': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
            'rappels_actifs': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
        }

    def clean_mot_de_passe(self):
        # Google affiche le mot de passe par groupes de 4 lettres : on retire les espaces.
        return ''.join((self.cleaned_data.get('mot_de_passe') or '').split())

    def clean(self):
        donnees = super().clean()
        if donnees.get('email_adresse') and not donnees.get('mot_de_passe') and not self.instance.email_mot_de_passe:
            self.add_error('mot_de_passe', "Indiquez le mot de passe d'application Google.")
        return donnees

    def save(self, commit=True):
        from core import envois

        reglages = super().save(commit=False)
        if self.cleaned_data.get('mot_de_passe'):
            reglages.email_mot_de_passe = envois.chiffrer(self.cleaned_data['mot_de_passe'])
        if commit:
            reglages.save()
        return reglages
