from pathlib import Path

from django import forms
from django.contrib.auth.forms import PasswordChangeForm
from core.models import (
    Proprietaire, Immeuble, Local, Bail, BailTarification, Occupant,
    Depense, CleRepartition, QuotePart, EstimationValeur,
    CreditImmobilier, Consommation, Regularisation, Ajustement,
    ChargeFiscale, Amortissement, VacanceLocative, Reglages,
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

class DepenseQuickForm(forms.ModelForm):
    """Formulaire rapide d'ajout de depense, optimise mobile."""

    class Meta:
        model = Depense
        fields = ['immeuble', 'libelle', 'montant', 'date', 'cle_repartition', 'date_debut', 'date_fin']
        widgets = {
            'immeuble': forms.Select(attrs={'class': INPUT_CLASS_MOBILE}),
            'libelle': forms.TextInput(attrs={'class': INPUT_CLASS_MOBILE, 'placeholder': 'Ex: Facture EDF'}),
            'montant': forms.NumberInput(attrs={'class': INPUT_CLASS_MOBILE, 'placeholder': '0,00', 'step': '0.01', 'inputmode': 'decimal'}),
            'date': forms.DateInput(attrs={'class': INPUT_CLASS_MOBILE, 'type': 'date'}),
            'cle_repartition': forms.Select(attrs={'class': INPUT_CLASS_MOBILE}),
            'date_debut': forms.DateInput(attrs={'class': INPUT_CLASS_MOBILE, 'type': 'date'}),
            'date_fin': forms.DateInput(attrs={'class': INPUT_CLASS_MOBILE, 'type': 'date'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['cle_repartition'].required = False
        self.fields['cle_repartition'].empty_label = "-- Aucune --"
        self.fields['date_debut'].required = False
        self.fields['date_fin'].required = False
        _dates_au_format_iso(self)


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
            'assurance_mensuelle',
        ]
        widgets = {
            'capital_emprunte': forms.NumberInput(attrs={'step': '0.01'}),
            'taux_interet': forms.NumberInput(attrs={'step': '0.001'}),
            'date_debut': forms.DateInput(attrs={'type': 'date'}),
            'assurance_mensuelle': forms.NumberInput(attrs={'step': '0.01'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['numero_pret'].required = False
        self.fields['assurance_mensuelle'].required = False


# ─── Depense (CRUD complet) ─────────────────────────────────────────────────

@_apply_css
class DepenseForm(forms.ModelForm):
    class Meta:
        model = Depense
        fields = ['immeuble', 'libelle', 'montant', 'date', 'cle_repartition', 'date_debut', 'date_fin',
                  'volume_m3', 'justificatif', 'payee_compte_perso']
        widgets = {
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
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
            'montant_provisions', 'solde', 'payee', 'date_paiement', 'notes',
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
        fields = ['nom', 'type_proprietaire', 'adresse', 'code_postal', 'ville']
        widgets = {
            'adresse': forms.Textarea(attrs={'rows': 2}),
        }


# ─── ChargeFiscale ───────────────────────────────────────────────────────────

@_apply_css
class ChargeFiscaleForm(forms.ModelForm):
    class Meta:
        model = ChargeFiscale
        fields = ['immeuble', 'annee', 'type_charge', 'montant', 'libelle', 'justificatif', 'payee_compte_perso']
        widgets = {
            'montant': forms.NumberInput(attrs={'step': '0.01'}),
            'justificatif': forms.ClearableFileInput(
                attrs={'accept': ','.join(EXTENSIONS_JUSTIFICATIF)}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['libelle'].required = False
        self.fields['justificatif'].required = False
        self.fields['justificatif'].help_text = "PDF, JPG ou PNG, 10 Mo maximum."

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
        fields = ['sauvegarde_active', 'sauvegarde_heure', 'sauvegarde_nombre_a_garder']
        widgets = {
            'sauvegarde_heure': forms.TimeInput(attrs={'type': 'time'}, format='%H:%M'),
            'sauvegarde_active': forms.CheckboxInput(attrs={'class': 'w-4 h-4'}),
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
