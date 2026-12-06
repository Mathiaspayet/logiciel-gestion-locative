from datetime import date, time
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from .archives import TYPES_ARCHIVE


class Proprietaire(models.Model):
    TYPE_CHOICES = [
        ('PARTICULIER', 'Particulier'),
        ('SOCIETE', 'Société'),
    ]
    nom = models.CharField(max_length=200, verbose_name="Nom ou Raison Sociale")
    adresse = models.TextField()
    ville = models.CharField(max_length=100)
    code_postal = models.CharField(max_length=20)
    type_proprietaire = models.CharField(max_length=20, choices=TYPE_CHOICES, default='PARTICULIER')
    suivi_comptable = models.BooleanField(
        default=True, verbose_name="Suivi par le comptable",
        help_text="Les factures et loyers de ses biens entrent dans le point trimestriel envoyé au "
                  "comptable. À décocher pour des biens déclarés soi-même (ex. revenus fonciers, 2044).")

    def __str__(self):
        return self.nom

    class Meta:
        verbose_name = "Propriétaire"
        verbose_name_plural = "Propriétaires"

class Immeuble(models.Model):
    REGIME_FISCAL_CHOICES = [
        ('REVENUS_FONCIERS', 'Revenus Fonciers (Réel)'),
        ('MICRO_FONCIER', 'Micro-Foncier'),
        ('LMNP_REEL', 'LMNP Réel'),
        ('LMNP_MICRO', 'LMNP Micro-BIC'),
        ('LMP', 'LMP'),
    ]

    proprietaire = models.ForeignKey(Proprietaire, on_delete=models.SET_NULL, null=True, blank=True, related_name='immeubles', verbose_name="Propriétaire / Bailleur")
    nom = models.CharField(max_length=200)
    adresse = models.TextField()
    ville = models.CharField(max_length=100)
    code_postal = models.CharField(max_length=20)
    date_creation = models.DateTimeField(auto_now_add=True)

    # Champs Acquisition (Phase 1)
    prix_achat = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Prix d'achat (hors frais)")
    date_achat = models.DateField(null=True, blank=True, verbose_name="Date d'acquisition")
    frais_notaire = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Frais de notaire")
    frais_agence = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Frais d'agence")
    regime_fiscal = models.CharField(max_length=20, choices=REGIME_FISCAL_CHOICES, default='REVENUS_FONCIERS', verbose_name="Régime fiscal")
    dossier_archives = models.CharField(
        max_length=500, blank=True, verbose_name="Dossier d'archives",
        help_text=(
            "Sous-dossier des archives du NAS où l'application (et Claude) a le droit "
            "d'enregistrer les documents de ce bien. Vide : aucune écriture."
        ),
    )

    def __str__(self):
        return f"{self.nom} - {self.ville}"

    @property
    def cout_total_acquisition(self):
        """Coût total d'acquisition : prix d'achat hors frais + frais annexes."""
        return (
            (self.prix_achat or Decimal('0'))
            + (self.frais_notaire or Decimal('0'))
            + (self.frais_agence or Decimal('0'))
        )

    class Meta:
        verbose_name = "Immeuble"
        verbose_name_plural = "Immeubles"

class Local(models.Model):
    TYPE_CHOICES = [
        ('APPART', 'Appartement'),
        ('COMMERCE', 'Local Commercial'),
        ('PARKING', 'Parking'),
        ('BUREAU', 'Bureau'),
    ]
    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='locaux')
    numero_porte = models.CharField(max_length=10)
    etage = models.IntegerField(default=0)
    surface_m2 = models.DecimalField(max_digits=6, decimal_places=2, verbose_name="Surface (m²)")
    type_local = models.CharField(max_length=20, choices=TYPE_CHOICES, default='APPART', verbose_name="Type de local")

    def __str__(self):
        return f"{self.immeuble.nom} - Porte {self.numero_porte}"

    def bail_en_cours(self, target_date=None):
        """Bail en cours a une date (aujourd'hui par defaut), ou None si le local est vacant.

        Parcourt self.baux.all() pour profiter des prefetch_related des vues.
        """
        if target_date is None:
            target_date = timezone.localdate()
        en_cours = [bail for bail in self.baux.all() if bail.est_en_cours(target_date)]
        en_cours.sort(key=lambda bail: bail.date_debut, reverse=True)
        return en_cours[0] if en_cours else None

    class Meta:
        verbose_name = "Local"
        verbose_name_plural = "Locaux"

class Bail(models.Model):
    TYPE_CHARGES_CHOICES = [
        ('PROVISION', 'Provision sur charges (Régularisation annuelle)'),
        ('FORFAIT', 'Forfait de charges (Pas de régularisation)'),
    ]
    FREQUENCE_CHOICES = [
        ('MENSUEL', 'Mensuel'),
        ('TRIMESTRIEL', 'Trimestriel'),
    ]
    local = models.ForeignKey(Local, on_delete=models.CASCADE, related_name='baux')
    type_charges = models.CharField(max_length=20, choices=TYPE_CHARGES_CHOICES, default='PROVISION')
    frequence_paiement = models.CharField(max_length=20, choices=FREQUENCE_CHOICES, default='MENSUEL', verbose_name="Fréquence de paiement")
    date_debut = models.DateField(default=timezone.now, verbose_name="Date d'entrée")
    date_fin = models.DateField(null=True, blank=True, verbose_name="Date de sortie")
    depot_garantie = models.DecimalField(max_digits=8, decimal_places=2, default=0.00, verbose_name="Dépôt de garantie")
    actif = models.BooleanField(default=True)
    quittance_auto = models.BooleanField(
        default=False, verbose_name="Quittance automatique par e-mail",
        help_text="Envoyée chaque période au(x) locataire(s), le jour choisi dans Réglages.")

    # Gestion de la TVA
    soumis_tva = models.BooleanField(default=False, verbose_name="Soumis à la TVA")
    taux_tva = models.DecimalField(max_digits=5, decimal_places=2, default=20.00, help_text="En % (ex: 20.00)")

    # NOTE: loyer_hc, charges, taxes, indice_reference, trimestre_reference
    # sont maintenant gérés via le modèle BailTarification (voir properties ci-dessous)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tarifs_cached = None

    @property
    def montant_tva(self):
        if not self.soumis_tva:
            return Decimal('0')
        montant = ((self.loyer_hc + self.charges) * self.taux_tva) / 100
        return montant.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def loyer_ttc(self):
        return self.loyer_hc + self.charges + self.taxes + self.montant_tva

    # === TARIFICATION HISTORY METHODS ===

    def _tarifications_cache(self):
        """Toutes les tarifications du bail, chargées une seule fois par instance.

        Passer par ce cache (au lieu d'un .filter() par appel) évite de repartir
        en base à chaque lecture de loyer, et laisse les prefetch_related des vues
        faire leur travail.
        """
        if self._tarifs_cached is None:
            self._tarifs_cached = sorted(
                self.tarifications.all(),
                key=lambda t: t.date_debut,
                reverse=True,
            )
        return self._tarifs_cached

    def vider_cache_tarifications(self):
        """À appeler après avoir créé ou modifié une tarification de ce bail."""
        self._tarifs_cached = None

    def est_en_cours(self, target_date=None):
        """Définition unique d'un bail « en cours », utilisée partout dans l'application.

        Il faut à la fois que la case « actif » soit cochée ET que la date soit
        comprise entre l'entrée et la sortie : un bail terminé resté coché, ou un
        bail signé qui n'a pas encore commencé, ne sont pas en cours.
        """
        if target_date is None:
            target_date = timezone.localdate()
        return (
            self.actif
            and self.date_debut <= target_date
            and (self.date_fin is None or self.date_fin >= target_date)
        )

    def get_tarification_at(self, target_date):
        """
        Récupère la tarification active à une date donnée.

        Retourne la tarification la plus récente (date_debut la plus proche)
        qui couvre la date cible.
        """
        for tarif in self._tarifications_cache():
            if tarif.date_debut <= target_date and (
                tarif.date_fin is None or tarif.date_fin >= target_date
            ):
                return tarif
        return None

    def get_tarification_avant(self, target_date):
        """Tarification en vigueur juste avant une date (sert de base à une révision).

        C'est celle qui couvre la veille ; à défaut (trou dans l'historique), la
        plus récente qui commence avant la date. Ne jamais prendre la tarification
        « actuelle » : si la révision a déjà été enregistrée, ce serait le nouveau
        loyer, et l'indexation serait appliquée deux fois.
        """
        from datetime import timedelta
        tarif = self.get_tarification_at(target_date - timedelta(days=1))
        if tarif:
            return tarif
        for tarif in self._tarifications_cache():  # trié du plus récent au plus ancien
            if tarif.date_debut < target_date:
                return tarif
        return None

    def get_tarifications_for_period(self, start_date, end_date):
        """Récupère toutes les tarifications qui chevauchent une période."""
        return [
            tarif for tarif in reversed(self._tarifications_cache())
            if tarif.date_debut <= end_date
            and (tarif.date_fin is None or tarif.date_fin >= start_date)
        ]

    @property
    def tarification_actuelle(self):
        """Tarification active aujourd'hui (date de Paris)."""
        return self.get_tarification_at(timezone.localdate())

    # === BACKWARD COMPATIBILITY PROPERTIES ===
    # Ces properties permettent d'accéder aux valeurs actuelles via bail.loyer_hc, bail.charges, etc.
    # même après la suppression des champs de la base de données

    @property
    def loyer_hc(self):
        """Loyer HC de la tarification actuelle."""
        tarif = self.tarification_actuelle
        return tarif.loyer_hc if tarif else Decimal('0')

    @property
    def charges(self):
        """Charges de la tarification actuelle."""
        tarif = self.tarification_actuelle
        return tarif.charges if tarif else Decimal('0')

    @property
    def taxes(self):
        """Taxes de la tarification actuelle."""
        tarif = self.tarification_actuelle
        return tarif.taxes if tarif else Decimal('0')

    @property
    def indice_reference(self):
        """Indice de référence de la tarification actuelle."""
        tarif = self.tarification_actuelle
        return tarif.indice_reference if tarif else None

    @property
    def trimestre_reference(self):
        """Trimestre de référence de la tarification actuelle."""
        tarif = self.tarification_actuelle
        return tarif.trimestre_reference if tarif else ""

    def __str__(self):
        return f"Bail {self.local} ({self.date_debut})"

    class Meta:
        verbose_name = "Bail"
        verbose_name_plural = "Baux"

class BailTarification(models.Model):
    """Historique des tarifications d'un bail."""

    # Relations
    bail = models.ForeignKey(
        Bail,
        on_delete=models.CASCADE,
        related_name='tarifications',
        verbose_name="Bail"
    )

    # Période de validité
    date_debut = models.DateField(
        verbose_name="Date de début",
        help_text="Date d'entrée en vigueur de cette tarification"
    )
    date_fin = models.DateField(
        null=True,
        blank=True,
        verbose_name="Date de fin",
        help_text="None = encore active"
    )

    # Montants (identiques aux champs actuels du Bail)
    loyer_hc = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        verbose_name="Loyer HC"
    )
    charges = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0.00,
        verbose_name="Provisions charges"
    )
    taxes = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        default=0.00,
        verbose_name="Taxes"
    )

    # Indexation (transféré depuis Bail)
    indice_reference = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Indice IRL/ILC"
    )
    trimestre_reference = models.CharField(
        max_length=20,
        blank=True,
        help_text="Ex: T1 2024"
    )

    # Audit
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Créée le"
    )
    reason = models.CharField(
        max_length=200,
        blank=True,
        verbose_name="Motif du changement",
        help_text="Ex: Révision IRL, Augmentation négociée, Tarification initiale"
    )
    notes = models.TextField(
        blank=True,
        verbose_name="Notes"
    )

    class Meta:
        verbose_name = "Tarification"
        verbose_name_plural = "Tarifications"
        ordering = ['-date_debut']
        constraints = [
            models.UniqueConstraint(
                fields=['bail'],
                condition=models.Q(date_fin__isnull=True),
                name='one_active_tarification_per_bail'
            ),
        ]

    def __str__(self):
        date_fin_str = self.date_fin.strftime('%d/%m/%Y') if self.date_fin else 'en cours'
        return f"{self.bail.local.numero_porte} - Du {self.date_debut.strftime('%d/%m/%Y')} au {date_fin_str}"

    def clean(self):
        """Validation des dates et des chevauchements avec les tarifications existantes."""
        from django.core.exceptions import ValidationError
        from django.db.models import Q
        errors = {}

        # 1. date_fin > date_debut
        if self.date_fin and self.date_fin <= self.date_debut:
            errors['date_fin'] = "La date de fin doit être postérieure à la date de début."

        # 2. Date début >= début du bail
        if self.bail_id and self.bail.date_debut:
            if self.date_debut < self.bail.date_debut:
                errors['date_debut'] = "La tarification ne peut pas commencer avant le début du bail."

        # 3. Vérifier le chevauchement avec les tarifications existantes en base
        if self.bail_id and self.date_debut:
            far_future = date(9999, 12, 31)
            my_fin = self.date_fin or far_future

            overlapping = self.bail.tarifications.filter(
                date_debut__lte=my_fin
            ).filter(
                Q(date_fin__gte=self.date_debut) | Q(date_fin__isnull=True)
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)

            if overlapping.exists():
                conflicts = overlapping.first()
                errors['date_debut'] = (
                    f"Chevauchement avec la tarification du "
                    f"{conflicts.date_debut.strftime('%d/%m/%Y')}."
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

        # Si l'instance de bail est deja chargee en memoire, son cache de
        # tarifications est perime : on l'invalide sans requete supplementaire.
        bail_charge = self._state.fields_cache.get('bail')
        if bail_charge is not None:
            bail_charge.vider_cache_tarifications()

class CleRepartition(models.Model):
    """Définit comment une catégorie de charges est répartie (ex: Charges Générales, Ascenseur, Eau)."""
    MODE_CHOICES = [
        ('TANTIEMES', 'Par Tantièmes (Surface/Millièmes)'),
        ('CONSOMMATION', 'Par Consommation (Compteurs)'),
    ]
    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='cles_repartition')
    nom = models.CharField(max_length=100, help_text="Ex: Charges Générales, Eau Froide, Taxe Ordures Ménagères")
    mode_repartition = models.CharField(max_length=20, choices=MODE_CHOICES, default='TANTIEMES', verbose_name="Mode de calcul")
    prix_unitaire = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True, verbose_name="Prix Unitaire (si consommation)", help_text="Ex: Prix du m3 d'eau. Inutile dès que les factures d'eau portent leurs m³ : le prix réel est alors calculé.")
    # Eau au compteur réel (core/eau.py) : compteur général moins les sous-compteurs
    local_du_reste = models.ForeignKey(
        'Local', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        verbose_name="Local qui paie le reste",
        help_text="Consommation du compteur général non relevée par les sous-compteurs (local sans "
                  "compteur, parties communes, fuites) : facturée à ce local.")

    def __str__(self):
        return f"{self.nom} ({self.immeuble.nom})"

    def clean(self):
        if self.local_du_reste_id:
            if self.mode_repartition != 'CONSOMMATION':
                raise ValidationError({'local_du_reste': "Seulement pour une clé au mode consommation."})
            if self.immeuble_id and self.local_du_reste.immeuble_id != self.immeuble_id:
                raise ValidationError({'local_du_reste': "Ce local n'appartient pas à cet immeuble."})

    class Meta:
        verbose_name = "Clé de répartition"
        verbose_name_plural = "Clés de répartition"

class QuotePart(models.Model):
    """Définit la part (tantièmes) d'un local pour une clé donnée."""
    cle = models.ForeignKey(CleRepartition, on_delete=models.CASCADE, related_name='quote_parts')
    local = models.ForeignKey(Local, on_delete=models.CASCADE, related_name='quote_parts')
    valeur = models.DecimalField(max_digits=10, decimal_places=2, help_text="Nombre de tantièmes ou m² pour ce local")

    class Meta:
        unique_together = ('cle', 'local')  # Un local ne peut apparaître qu'une fois par clé
        verbose_name = "Quote-part"
        verbose_name_plural = "Quote-parts"

    def __str__(self):
        return f"{self.local.numero_porte} : {self.valeur}"

    def clean(self):
        """Le local et la clé doivent appartenir au même immeuble."""
        if self.cle_id and self.local_id and self.local.immeuble_id != self.cle.immeuble_id:
            raise ValidationError({
                'local': "Ce local n'appartient pas à l'immeuble de la clé de répartition."
            })

class Depense(models.Model):
    """Une facture payée par le propriétaire, à répartir."""
    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='depenses')
    cle_repartition = models.ForeignKey(CleRepartition, on_delete=models.SET_NULL, null=True, related_name='depenses')
    date = models.DateField()
    libelle = models.CharField(max_length=200, help_text="Ex: Facture EDF Parties Communes")
    montant = models.DecimalField(max_digits=10, decimal_places=2)
    date_debut = models.DateField(null=True, blank=True, verbose_name="Début période", help_text="Optionnel : Si la dépense couvre une période")
    date_fin = models.DateField(null=True, blank=True, verbose_name="Fin période")
    # Facture du fournisseur (photo ou PDF). Peut être le même fichier qu'une
    # pièce reçue (core/pieces.py) : voir fichier_encore_utilise().
    justificatif = models.FileField(upload_to='justificatifs/%Y/', null=True, blank=True,
                                    verbose_name="Justificatif")
    payee_compte_perso = models.BooleanField(
        default=False, verbose_name="Payée depuis le compte personnel",
        help_text="Signalé au comptable dans le point trimestriel.")
    # TVA (baux soumis à la TVA) : le propriétaire récupère la TVA de ses factures sur la
    # part du locataire concerné ; sa régularisation part donc du hors taxe, et ajoute la
    # TVA sur le solde des charges, mais pas sur celui des taxes (taxe foncière...).
    montant_tva = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Dont TVA (€)",
        help_text="TVA indiquée sur la facture (0 si aucune). Sert à la régularisation des baux "
                  "soumis à la TVA, qui part du montant hors taxe.")
    est_une_taxe = models.BooleanField(
        default=False, verbose_name="C'est une taxe (taxe foncière, ordures ménagères...)",
        help_text="Pour un bail soumis à la TVA, le solde des taxes est refacturé sans TVA.")
    # Facture d'eau (clé au mode consommation) : m³ du compteur général sur la période
    volume_m3 = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, verbose_name="Volume facturé (m³)",
        help_text="Facture d'eau : m³ du compteur général sur la période de la facture. Le prix réel "
                  "du m³ en est déduit (montant ÷ m³).")

    def __str__(self):
        return f"{self.date} - {self.libelle} ({self.montant}€)"

    @property
    def montant_ht(self):
        """Montant hors taxe (TTC moins la TVA indiquée ; le TTC si la TVA n'est pas connue)."""
        return self.montant - (self.montant_tva or 0)

    def clean(self):
        """Clé du même immeuble, période cohérente."""
        erreurs = {}
        if (
            self.cle_repartition_id and self.immeuble_id
            and self.cle_repartition.immeuble_id != self.immeuble_id
        ):
            erreurs['cle_repartition'] = (
                "Cette clé de répartition appartient à un autre immeuble."
            )
        if self.date_debut and self.date_fin and self.date_fin < self.date_debut:
            erreurs['date_fin'] = "La fin de période doit suivre son début."
        if self.montant_tva is not None and self.montant is not None and not 0 <= self.montant_tva <= self.montant:
            erreurs['montant_tva'] = "La TVA doit être comprise entre 0 et le montant de la facture."
        if self.volume_m3 is not None:
            if self.volume_m3 <= 0:
                erreurs['volume_m3'] = "Le volume doit être positif."
            if not (self.date_debut and self.date_fin):
                erreurs['date_debut'] = "Facture d'eau : indiquer la période couverte (début et fin)."
            if self.cle_repartition_id and self.cle_repartition.mode_repartition != 'CONSOMMATION':
                erreurs['cle_repartition'] = "Facture d'eau : choisir une clé au mode consommation."
            if not self.cle_repartition_id:
                erreurs['cle_repartition'] = "Facture d'eau : choisir la clé de l'eau (mode consommation)."
        if erreurs:
            raise ValidationError(erreurs)

    class Meta:
        verbose_name = "Dépense"
        verbose_name_plural = "Dépenses"

class Consommation(models.Model):
    """Relevé de compteur pour un local spécifique."""
    local = models.ForeignKey(Local, on_delete=models.CASCADE, related_name='consommations')
    cle_repartition = models.ForeignKey(CleRepartition, on_delete=models.CASCADE, related_name='consommations', verbose_name="Type de fluide")
    date_debut = models.DateField(null=True, blank=True, verbose_name="Début période conso", help_text="Date du précédent relevé")
    date_releve = models.DateField(default=timezone.now, verbose_name="Date du relevé")
    index_debut = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Ancien Index")
    index_fin = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Nouvel Index")
    
    @property
    def quantite(self):
        return self.index_fin - self.index_debut

    def clean(self):
        """Un relevé de compteur ne peut pas décroître."""
        if self.index_debut is not None and self.index_fin is not None:
            if self.index_fin < self.index_debut:
                raise ValidationError({
                    'index_fin': "Le nouvel index ne peut pas être inférieur à l'ancien index."
                })
        if self.date_debut and self.date_releve and self.date_debut > self.date_releve:
            raise ValidationError({
                'date_debut': "Le début de période doit précéder la date du relevé."
            })
        if (
            self.local_id and self.cle_repartition_id
            and self.local.immeuble_id != self.cle_repartition.immeuble_id
        ):
            raise ValidationError({
                'cle_repartition': "Ce compteur appartient à un autre immeuble que le local."
            })

    def __str__(self):
        return f"{self.local} - {self.cle_repartition.nom} : {self.quantite}"

    class Meta:
        verbose_name = "Relevé Compteur"
        verbose_name_plural = "Relevés Compteurs"

class Ajustement(models.Model):
    """Ligne manuelle ajoutée à la régularisation (positive ou négative)."""
    bail = models.ForeignKey(Bail, on_delete=models.CASCADE, related_name='ajustements')
    date = models.DateField(default=timezone.now, help_text="La date détermine l'année de régularisation")
    libelle = models.CharField(max_length=200, verbose_name="Libellé de la ligne")
    montant = models.DecimalField(max_digits=8, decimal_places=2, help_text="Mettre un montant négatif pour une déduction")

    class Meta:
        verbose_name = "Ajustement manuel"
        verbose_name_plural = "Ajustements manuels"

class Occupant(models.Model):
    ROLE_CHOICES = [
        ('LOCATAIRE', 'Locataire (Habitant)'),
        ('GARANT', 'Garant (Caution)'),
    ]
    bail = models.ForeignKey(Bail, on_delete=models.CASCADE, related_name='occupants')
    nom = models.CharField(max_length=100)
    prenom = models.CharField(max_length=100)
    email = models.EmailField(blank=True)
    telephone = models.CharField(max_length=20, blank=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='LOCATAIRE')

    def __str__(self):
        return f"{self.nom} {self.prenom} ({self.get_role_display()})"

    class Meta:
        verbose_name = "Occupant"
        verbose_name_plural = "Occupants"

class Regularisation(models.Model):
    """Historique des régularisations effectuées."""
    bail = models.ForeignKey(Bail, on_delete=models.CASCADE, related_name='regularisations')
    date_creation = models.DateTimeField(auto_now_add=True, verbose_name="Fait le")
    date_debut = models.DateField(verbose_name="Début période")
    date_fin = models.DateField(verbose_name="Fin période")
    montant_reel = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Total Réel")
    montant_provisions = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Total Provisions")
    solde = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Solde (A payer/Rendre)")
    montant_tva = models.DecimalField(max_digits=10, decimal_places=2, default=0, verbose_name="Dont TVA",
                                      help_text="Bail soumis à la TVA : TVA comprise dans le solde.")

    # Nouveaux champs de suivi des paiements
    payee = models.BooleanField(default=False, verbose_name="Payée")
    date_paiement = models.DateField(null=True, blank=True, verbose_name="Date de paiement")
    notes = models.TextField(blank=True, verbose_name="Notes / Commentaires")

    def __str__(self):
        return f"Régul du {self.date_debut} au {self.date_fin} ({self.solde}€)"

    def clean(self):
        """Validation des champs de paiement."""
        from django.core.exceptions import ValidationError

        # Date de paiement uniquement si payée
        if self.date_paiement and not self.payee:
            raise ValidationError({
                'date_paiement': 'Une date de paiement ne peut être définie que si la régularisation est marquée comme payée.'
            })

        # Date de paiement après date de création
        if self.date_paiement and self.date_creation:
            if self.date_paiement < self.date_creation.date():
                raise ValidationError({
                    'date_paiement': 'La date de paiement ne peut pas être antérieure à la date de création.'
                })

    class Meta:
        verbose_name = "Régularisation"
        verbose_name_plural = "Régularisations"
        ordering = ['-date_creation']
        constraints = [
            # Rejouer le même décompte ne doit pas empiler des doublons dans l'historique.
            models.UniqueConstraint(
                fields=['bail', 'date_debut', 'date_fin'],
                name='une_regularisation_par_periode',
            ),
        ]


# =============================================================================
# GESTION DE PATRIMOINE - Nouveaux modèles
# =============================================================================

class EstimationValeur(models.Model):
    """Historique des estimations de valeur d'un immeuble."""
    SOURCE_CHOICES = [
        ('MANUELLE', 'Estimation manuelle'),
        ('AGENT', 'Agent immobilier'),
        ('NOTAIRE', 'Notaire'),
        ('DVF', 'Données DVF'),
    ]

    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='estimations')
    date_estimation = models.DateField(verbose_name="Date de l'estimation")
    valeur_estimee = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Valeur estimée (€)")
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='MANUELLE')
    notes = models.TextField(blank=True, verbose_name="Notes / Commentaires")

    def __str__(self):
        return f"{self.immeuble.nom} - {self.valeur_estimee}€ ({self.date_estimation})"

    class Meta:
        verbose_name = "Estimation de valeur"
        verbose_name_plural = "Estimations de valeur"
        ordering = ['-date_estimation']


class CreditImmobilier(models.Model):
    """Crédits immobiliers liés à un immeuble."""
    TYPE_CREDIT_CHOICES = [
        ('AMORTISSABLE', 'Amortissable'),
        ('IN_FINE', 'In Fine'),
    ]

    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='credits')
    nom_banque = models.CharField(max_length=100, verbose_name="Nom de la banque")
    numero_pret = models.CharField(max_length=50, blank=True, verbose_name="Numéro de prêt")
    capital_emprunte = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Capital emprunté (€)")
    taux_interet = models.DecimalField(max_digits=5, decimal_places=3, verbose_name="Taux d'intérêt (%)", help_text="Ex: 2.5 pour 2,5%")
    duree_mois = models.PositiveIntegerField(verbose_name="Durée (mois)")
    date_debut = models.DateField(verbose_name="Date de début du prêt")
    type_credit = models.CharField(max_length=20, choices=TYPE_CREDIT_CHOICES, default='AMORTISSABLE')
    assurance_mensuelle = models.DecimalField(max_digits=8, decimal_places=2, default=0, verbose_name="Assurance mensuelle (€)")
    # Mensualité exacte de la banque, quand elle diffère de quelques centimes du calcul.
    mensualite_imposee = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name="Mensualité hors assurance imposée (€)",
        help_text="Facultatif : mensualité exacte de la banque (hors assurance), utilisée à la place de la "
                  "mensualité calculée. Crédit amortissable seulement.")

    def __str__(self):
        return f"{self.nom_banque} - {self.capital_emprunte}€ ({self.immeuble.nom})"

    def clean(self):
        """Un crédit doit être calculable : durée et capital strictement positifs."""
        erreurs = {}
        if not self.duree_mois:
            erreurs['duree_mois'] = "La durée doit être d'au moins 1 mois."
        if self.capital_emprunte is not None and self.capital_emprunte <= 0:
            erreurs['capital_emprunte'] = "Le capital emprunté doit être strictement positif."
        if self.taux_interet is not None and self.taux_interet < 0:
            erreurs['taux_interet'] = "Le taux d'intérêt ne peut pas être négatif."
        if self.mensualite_imposee is not None:
            if self.mensualite_imposee <= 0:
                erreurs['mensualite_imposee'] = "La mensualité imposée doit être strictement positive."
            elif self.type_credit == 'IN_FINE':
                erreurs['mensualite_imposee'] = "La mensualité imposée ne sert qu'aux crédits amortissables."
            elif self.capital_emprunte and self.taux_interet is not None:
                interets = (self.capital_emprunte * self.taux_interet / 1200).quantize(Decimal('0.01'), ROUND_HALF_UP)
                if self.mensualite_imposee <= interets:
                    erreurs['mensualite_imposee'] = (
                        f"La mensualité imposée ne couvre pas les intérêts du premier mois ({interets} €).")
        if erreurs:
            raise ValidationError(erreurs)
        # Les recalages déjà saisis doivent rester possibles avec les nouvelles conditions.
        if self.pk and self.recalages.exists():
            from .patrimoine_calculators import CreditGenerator, ErreurEcheancier
            if self.type_credit != 'AMORTISSABLE':
                raise ValidationError({'type_credit': "Ce crédit a des recalages : il doit rester amortissable "
                                                      "(supprimer d'abord ses recalages)."})
            try:
                CreditGenerator(self).generer_echeancier()
            except ErreurEcheancier as erreur:
                raise ValidationError(f"Avec ces conditions, les recalages du crédit ne tiennent plus : {erreur}")

    @property
    def mensualite_hors_assurance(self):
        """Mensualité hors assurance en vigueur aujourd'hui (voir mensualite_en_vigueur)."""
        return self.mensualite_en_vigueur()

    def mensualite_en_vigueur(self, a_date=None):
        """Mensualité hors assurance appliquée à cette date (aujourd'hui par défaut) :
        celle du dernier recalage qui en indique une, sinon la mensualité imposée,
        sinon la mensualité calculée."""
        return self.mensualite_et_origine(a_date)[0]

    def mensualite_et_origine(self, a_date=None):
        """(mensualité hors assurance en vigueur, d'où elle vient en toutes lettres)."""
        if self.type_credit != 'AMORTISSABLE':
            return self.mensualite_calculee, "calculée"
        if self.pk:
            recalage = (self.recalages.filter(date__lte=a_date or timezone.localdate(),
                                              mensualite_hors_assurance__isnull=False)
                        .order_by('-date').first())
            if recalage:
                return recalage.mensualite_hors_assurance, f"recalage du {recalage.date:%d/%m/%Y}"
        if self.mensualite_imposee:
            return self.mensualite_imposee, "imposée (chiffre de la banque)"
        return self.mensualite_calculee, "calculée"

    @property
    def mensualite_calculee(self):
        """Calcule la mensualité hors assurance (formule prêt amortissable)."""
        capital = Decimal(str(self.capital_emprunte))
        taux = Decimal(str(self.taux_interet))
        taux_mensuel = taux / 100 / 12
        n = self.duree_mois

        if not n:
            return Decimal('0.00')

        if self.type_credit == 'IN_FINE':
            # Capital x taux exact, puis une seule division (comme l'échéancier)
            return (capital * taux / 1200).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if taux_mensuel == 0:
            return (capital / n).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        mensualite = capital * (taux_mensuel * (1 + taux_mensuel) ** n) / ((1 + taux_mensuel) ** n - 1)
        return mensualite.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def mensualite(self):
        """Mensualité totale avec assurance."""
        return self.mensualite_hors_assurance + (self.assurance_mensuelle or Decimal('0'))

    @property
    def date_fin_prevue(self):
        """Date de fin d'après la durée du contrat."""
        from dateutil.relativedelta import relativedelta
        return self.date_debut + relativedelta(months=self.duree_mois)

    @property
    def date_fin(self):
        """Date de la dernière échéance : celle de l'échéancier enregistré (un recalage
        peut l'avancer ou la reculer), sinon la date prévue par le contrat."""
        if self.pk:
            derniere = self.echeances.order_by('-numero_echeance').values_list('date_echeance', flat=True).first()
            if derniere:
                return derniere
        return self.date_fin_prevue

    def est_en_cours(self, target_date=None):
        """Le prêt est-il encore remboursé à cette date (aujourd'hui par défaut) ?

        Un prêt déjà soldé, ou qui n'a pas encore démarré, ne pèse pas sur le
        cash-flow ni sur le taux d'endettement.
        """
        if target_date is None:
            target_date = timezone.localdate()
        return self.date_debut <= target_date <= self.date_fin

    @property
    def capital_restant_du(self):
        """Capital restant dû à la date du jour."""
        return self.get_capital_restant_du_at(timezone.localdate())

    def get_capital_restant_du_at(self, target_date):
        """Calcule le capital restant dû à une date donnée (Decimal pour la précision)."""
        capital = Decimal(str(self.capital_emprunte))

        if target_date < self.date_debut:
            return capital
        if target_date >= self.date_fin:
            return Decimal('0.00')
        if self.type_credit == 'IN_FINE':
            return capital

        # Avec un échéancier en base : le capital restant dû après la dernière
        # échéance passée (même chiffre que le tableau, au centime près).
        if self.pk:
            echeances = list(self.echeances.all())
            if echeances:
                passees = [e for e in echeances if e.date_echeance <= target_date]
                if not passees:
                    return capital
                return max(passees, key=lambda e: e.numero_echeance).capital_restant_du

        # Sans échéancier : formule (approchée, mensualité non arrondie).
        # Compter le nombre de mois écoulés
        from dateutil.relativedelta import relativedelta
        delta = relativedelta(target_date, self.date_debut)
        mois_ecoules = delta.years * 12 + delta.months

        taux_mensuel = Decimal(str(self.taux_interet)) / 100 / 12
        n = self.duree_mois

        if taux_mensuel == 0:
            crd = capital - (capital / n * mois_ecoules)
        else:
            mensualite = capital * (taux_mensuel * (1 + taux_mensuel) ** n) / ((1 + taux_mensuel) ** n - 1)
            crd = (
                capital * ((1 + taux_mensuel) ** mois_ecoules)
                - mensualite * (((1 + taux_mensuel) ** mois_ecoules - 1) / taux_mensuel)
            )

        return max(Decimal('0'), crd.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    class Meta:
        verbose_name = "Crédit immobilier"
        verbose_name_plural = "Crédits immobiliers"


class EcheanceCredit(models.Model):
    """Échéancier détaillé d'un crédit immobilier."""
    credit = models.ForeignKey(CreditImmobilier, on_delete=models.CASCADE, related_name='echeances')
    date_echeance = models.DateField(verbose_name="Date d'échéance")
    numero_echeance = models.PositiveIntegerField(verbose_name="N° échéance")
    capital_rembourse = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Capital remboursé")
    interets = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Intérêts")
    assurance = models.DecimalField(max_digits=8, decimal_places=2, verbose_name="Assurance")
    capital_restant_du = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Capital restant dû")
    payee = models.BooleanField(default=False, verbose_name="Payée")
    date_paiement = models.DateField(null=True, blank=True, verbose_name="Date de paiement")

    @property
    def mensualite_totale(self):
        """Total de l'échéance."""
        return self.capital_rembourse + self.interets + self.assurance

    def __str__(self):
        return f"Échéance {self.numero_echeance} - {self.date_echeance}"

    class Meta:
        verbose_name = "Échéance de crédit"
        verbose_name_plural = "Échéances de crédit"
        ordering = ['credit', 'numero_echeance']
        unique_together = ('credit', 'numero_echeance')


class RecalageCredit(models.Model):
    """Chiffres réels de la banque à une échéance : l'échéancier repart du capital
    restant dû réel (et, s'il est indiqué, de la mensualité réelle). Voir
    CreditGenerator.generer_echeancier()."""
    credit = models.ForeignKey(CreditImmobilier, on_delete=models.CASCADE, related_name='recalages')
    date = models.DateField(verbose_name="Date de l'échéance",
                            help_text="Date exacte d'une échéance du crédit.")
    capital_restant_du_reel = models.DecimalField(
        max_digits=12, decimal_places=2, verbose_name="Capital restant dû réel (€)",
        help_text="Capital restant dû affiché par la banque après cette échéance.")
    mensualite_hors_assurance = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name="Mensualité hors assurance réelle (€)",
        help_text="Facultatif : mensualité de la banque à partir de cette échéance.")
    source = models.CharField(max_length=200, blank=True, verbose_name="Source / commentaire",
                              help_text="Ex. : site de la banque, consulté le 06/12/2026.")
    cree_le = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Recalage du {self.date:%d/%m/%Y} : {self.capital_restant_du_reel} €"

    def clean(self):
        erreurs = {}
        if self.capital_restant_du_reel is not None and self.capital_restant_du_reel < 0:
            erreurs['capital_restant_du_reel'] = "Le capital restant dû ne peut pas être négatif."
        if self.mensualite_hors_assurance is not None and self.mensualite_hors_assurance <= 0:
            erreurs['mensualite_hors_assurance'] = "La mensualité doit être strictement positive."
        credit = self.credit if self.credit_id else None
        if credit is not None and not erreurs:
            if credit.type_credit != 'AMORTISSABLE':
                erreurs['credit'] = "Le recalage ne s'applique qu'aux crédits amortissables."
            elif self.capital_restant_du_reel is not None and self.capital_restant_du_reel > credit.capital_emprunte:
                erreurs['capital_restant_du_reel'] = (
                    f"Plus que le capital emprunté ({credit.capital_emprunte} €) : vérifier le montant.")
        if erreurs:
            raise ValidationError(erreurs)
        if credit is not None and self.date and self.capital_restant_du_reel is not None:
            from .patrimoine_calculators import CreditGenerator, ErreurEcheancier
            autres = [r for r in credit.recalages.all() if r.pk != self.pk]
            try:
                CreditGenerator(credit).generer_echeancier(recalages=autres + [self])
            except ErreurEcheancier as erreur:
                raise ValidationError({'date': str(erreur)})

    class Meta:
        verbose_name = "Recalage de crédit"
        verbose_name_plural = "Recalages de crédit"
        ordering = ['credit', 'date']
        unique_together = ('credit', 'date')


class InteretsReelsCredit(models.Model):
    """Intérêts d'une année donnés par l'attestation fiscale de la banque : ils
    remplacent, pour ce crédit et cette année, les intérêts calculés dans le
    bilan fiscal."""
    credit = models.ForeignKey(CreditImmobilier, on_delete=models.CASCADE, related_name='interets_reels')
    annee = models.PositiveIntegerField(verbose_name="Année")
    montant = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Intérêts réels de l'année (€)",
                                  help_text="Montant de l'attestation fiscale de la banque (hors assurance).")
    source = models.CharField(max_length=200, blank=True, verbose_name="Source / commentaire",
                              help_text="Ex. : attestation fiscale reçue le 15/01/2026.")

    def __str__(self):
        return f"Intérêts réels {self.annee} : {self.montant} €"

    def clean(self):
        erreurs = {}
        if self.montant is not None and self.montant < 0:
            erreurs['montant'] = "Les intérêts ne peuvent pas être négatifs."
        if self.annee is not None and not 1990 <= self.annee <= 2100:
            erreurs['annee'] = "Année invalide."
        if erreurs:
            raise ValidationError(erreurs)

    class Meta:
        verbose_name = "Intérêts réels d'une année"
        verbose_name_plural = "Intérêts réels annuels"
        ordering = ['credit', 'annee']
        unique_together = ('credit', 'annee')


class ChargeFiscale(models.Model):
    """Charge non récupérable : payée par le propriétaire, jamais refacturée aux locataires.

    Reprise dans le bilan fiscal (charges déductibles) et dans le point trimestriel
    au comptable (trimestre de la date de facture).
    """
    TYPE_CHARGE_CHOICES = [
        ('INTERETS', 'Intérêts d\'emprunt'),
        ('ASSURANCE_EMPRUNT', 'Assurance emprunt'),
        ('ASSURANCE_PNO', 'Assurance PNO'),
        ('TRAVAUX', 'Travaux'),
        ('TAXE_FONCIERE', 'Taxe foncière'),
        ('FRAIS_GESTION', 'Frais de gestion'),
        ('FRAIS_COMPTABLE', 'Frais comptables'),
        ('FRAIS_COPROPRIETE', 'Charges copropriété non récupérables'),
        ('FONDS_TRAVAUX', 'Fonds de travaux de copropriété (loi Alur)'),
        ('AUTRES', 'Autres charges'),
    ]

    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='charges_fiscales')
    type_charge = models.CharField(max_length=30, choices=TYPE_CHARGE_CHOICES, verbose_name="Type de charge")
    date_facture = models.DateField(null=True, blank=True, verbose_name="Date de la facture",
                                    help_text="Place la facture dans le bon trimestre du point comptable.")
    annee = models.PositiveIntegerField(verbose_name="Année fiscale",
                                        help_text="Par défaut, l'année de la facture.")
    montant = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Montant (€)")
    libelle = models.CharField(max_length=200, blank=True, verbose_name="Libellé détaillé")
    justificatif = models.FileField(upload_to='justificatifs_fiscaux/', null=True, blank=True, verbose_name="Justificatif")
    payee_compte_perso = models.BooleanField(
        default=False, verbose_name="Payée depuis le compte personnel",
        help_text="Signalé au comptable dans le point trimestriel.")
    date_creation = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.get_type_charge_display()} {self.annee} - {self.montant}€"

    @property
    def date_comptable(self):
        """Date retenue pour le point comptable : celle de la facture, sinon celle de la saisie."""
        return self.date_facture or timezone.localtime(self.date_creation).date()

    class Meta:
        verbose_name = "Charge non récupérable"
        verbose_name_plural = "Charges non récupérables"
        ordering = ['-annee', 'type_charge']


class ReleveCopropriete(models.Model):
    """Une ligne du compte de copropriété d'un bien : appel de provisions, appel de travaux
    ou solde de l'exercice (régularisation annuelle du syndic).

    Chaque relevé est découpé (core/copropriete.py) en trois fiches tenues à jour :
    - la part locative -> une dépense à répartir (régularisation du locataire) ;
    - le fonds de travaux -> une charge « fonds de travaux » ;
    - le reste -> une charge de copropriété non récupérable.
    Pour un solde d'exercice, la part locative est la différence entre le total
    locatif réel de l'exercice (décompte annuel du syndic) et les parts locatives
    déjà comptées dans les appels de cet exercice.
    """
    NATURE_CHOICES = [
        ('PROVISION', 'Appel de provisions (charges courantes)'),
        ('TRAVAUX', 'Appel de travaux ou exceptionnel'),
        ('SOLDE', "Solde de l'exercice (régularisation du syndic)"),
    ]
    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='releves_copropriete')
    nature = models.CharField(max_length=20, choices=NATURE_CHOICES, default='PROVISION')
    date = models.DateField(verbose_name="Date de l'appel ou du solde",
                            help_text="Sert aussi d'année de paiement pour l'aide à la déclaration.")
    date_debut = models.DateField(verbose_name="Début de la période",
                                  help_text="Trimestre de l'appel ; exercice entier pour un solde.")
    date_fin = models.DateField(verbose_name="Fin de la période")
    montant = models.DecimalField(
        max_digits=10, decimal_places=2, verbose_name="Montant total (€)",
        help_text="Total appelé, fonds de travaux compris. Solde en votre faveur : montant négatif.")
    part_locative = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Dont part locative (€)",
        help_text="Colonne « Locatif » / « Charges locatives » du syndic : ce qui est récupérable sur le "
                  "locataire. Pour un solde d'exercice, elle est calculée.")
    fonds_travaux = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name="Dont fonds de travaux (€)",
        help_text="Ligne « Fonds travaux Alur » de l'appel, comprise dans le montant total.")
    locatif_reel_exercice = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name="Solde : total locatif réel de l'exercice (€)",
        help_text="Solde d'exercice seulement : total de la colonne locative du décompte annuel du "
                  "syndic. Vide = estimation, dans la même proportion que les appels de l'exercice.")
    cle_repartition = models.ForeignKey(
        CleRepartition, on_delete=models.SET_NULL, null=True, blank=True, related_name='releves_copropriete',
        verbose_name="Clé de répartition de la part locative",
        help_text="Vide : pour un bien d'un seul local, une clé « Charges de copropriété » est créée.")
    libelle = models.CharField(max_length=200, blank=True, verbose_name="Libellé")
    justificatif = models.FileField(upload_to='justificatifs/%Y/', null=True, blank=True,
                                    verbose_name="Justificatif")
    # Fiches tenues à jour par core/copropriete.py (ne pas les modifier à la main)
    depense = models.OneToOneField(Depense, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='releve_copropriete', editable=False)
    charge = models.OneToOneField(ChargeFiscale, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='releve_copropriete', editable=False)
    charge_fonds = models.OneToOneField(ChargeFiscale, on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name='releve_copropriete_fonds', editable=False)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Relevé de copropriété"
        verbose_name_plural = "Relevés de copropriété"
        ordering = ['-date', '-pk']

    def __str__(self):
        return f"{self.description} ({self.montant}€)"

    @property
    def description(self):
        """« Appel de provisions du 01/10/2026 au 31/12/2026 », « Solde de l'exercice 2025 »..."""
        if self.libelle:
            return self.libelle
        periode = f"du {self.date_debut:%d/%m/%Y} au {self.date_fin:%d/%m/%Y}"
        if self.nature == 'SOLDE':
            return f"Solde de l'exercice {periode}"
        return f"{'Appel de travaux' if self.nature == 'TRAVAUX' else 'Appel de provisions'} {periode}"

    @property
    def non_locatif(self):
        """Ce qui reste à la charge du propriétaire, hors fonds de travaux."""
        return self.montant - self.fonds_travaux - self.part_locative

    LIENS_GERES = ('depense', 'charge', 'charge_fonds')

    def save(self, *args, **kwargs):
        # Les liens vers les fiches appartiennent à core/copropriete.py : un objet resté en mémoire
        # (liens pas encore connus) ne doit jamais les effacer, sinon une fiche serait recréée en double.
        if self.pk:
            actuels = ReleveCopropriete.objects.filter(pk=self.pk).values(
                *(f'{nom}_id' for nom in self.LIENS_GERES)).first()
            for nom, valeur in (actuels or {}).items():
                setattr(self, nom, valeur)
        super().save(*args, **kwargs)

    def relire_les_fiches(self):
        """Remet à jour cet objet après la synchronisation (liens et part locative calculée)."""
        actuels = ReleveCopropriete.objects.filter(pk=self.pk).values(
            'part_locative', *(f'{nom}_id' for nom in self.LIENS_GERES)).first()
        for nom, valeur in (actuels or {}).items():
            setattr(self, nom, valeur)
        for nom in self.LIENS_GERES:
            self._state.fields_cache.pop(nom, None)

    def clean(self):
        erreurs = {}
        if self.date_debut and self.date_fin and self.date_fin < self.date_debut:
            erreurs['date_fin'] = "La fin de période doit suivre son début."
        montant, fonds = self.montant, self.fonds_travaux or Decimal('0')
        if self.nature == 'SOLDE':
            if fonds:
                erreurs['fonds_travaux'] = "Un solde d'exercice ne contient pas de fonds de travaux."
            if self.locatif_reel_exercice is not None and self.locatif_reel_exercice < 0:
                erreurs['locatif_reel_exercice'] = "Le total locatif réel ne peut pas être négatif."
            if self.immeuble_id and self.date_debut and self.date_fin:
                autres = ReleveCopropriete.objects.filter(
                    immeuble_id=self.immeuble_id, nature='SOLDE',
                    date_debut__lte=self.date_fin, date_fin__gte=self.date_debut).exclude(pk=self.pk)
                if autres.exists():
                    erreurs['date_debut'] = "Un solde est déjà enregistré pour cet exercice."
        elif montant is not None:
            if self.locatif_reel_exercice is not None:
                erreurs['locatif_reel_exercice'] = "Ce champ ne sert que pour un solde d'exercice."
            if montant < 0:
                erreurs['montant'] = "Un appel ne peut pas être négatif (un remboursement est un solde d'exercice)."
            elif not 0 <= fonds <= montant:
                erreurs['fonds_travaux'] = "Le fonds de travaux doit être compris entre 0 et le montant total."
            elif not 0 <= (self.part_locative or 0) <= montant - fonds:
                erreurs['part_locative'] = ("La part locative doit être comprise entre 0 et le montant "
                                            "hors fonds de travaux.")
        if (self.cle_repartition_id and self.immeuble_id
                and self.cle_repartition.immeuble_id != self.immeuble_id):
            erreurs['cle_repartition'] = "Cette clé de répartition appartient à un autre immeuble."
        if erreurs:
            raise ValidationError(erreurs)


class Amortissement(models.Model):
    """Tableau d'amortissement pour LMNP (optionnel)."""
    TYPE_BIEN_CHOICES = [
        ('IMMEUBLE', 'Immeuble (bâti)'),
        ('MOBILIER', 'Mobilier'),
        ('TRAVAUX', 'Travaux'),
    ]

    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, related_name='amortissements')
    type_bien = models.CharField(max_length=20, choices=TYPE_BIEN_CHOICES, verbose_name="Type de bien")
    libelle = models.CharField(max_length=200, verbose_name="Libellé")
    valeur_origine = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Valeur d'origine (€)")
    date_mise_service = models.DateField(verbose_name="Date de mise en service")
    duree_amortissement = models.PositiveIntegerField(verbose_name="Durée d'amortissement (années)")

    @property
    def dotation_annuelle(self):
        """Dotation annuelle aux amortissements."""
        if not self.duree_amortissement:
            return Decimal('0.00')
        return (Decimal(str(self.valeur_origine)) / self.duree_amortissement).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    @property
    def date_fin_amortissement(self):
        """Date de fin d'amortissement."""
        from dateutil.relativedelta import relativedelta
        return self.date_mise_service + relativedelta(years=self.duree_amortissement)

    def get_valeur_nette_comptable(self, target_date):
        """Valeur nette comptable à une date donnée."""
        if target_date < self.date_mise_service:
            return Decimal(str(self.valeur_origine))
        if target_date >= self.date_fin_amortissement:
            return Decimal('0.00')

        from dateutil.relativedelta import relativedelta
        delta = relativedelta(target_date, self.date_mise_service)
        # Prorata au mois près (plus précis que le seuil 6 mois)
        mois_ecoules = delta.years * 12 + delta.months
        # Numérateur exact puis une seule division (pas d'arrondi intermédiaire)
        valeur = Decimal(str(self.valeur_origine))
        amortissement_cumule = valeur * mois_ecoules / (self.duree_amortissement * 12)
        vnc = valeur - amortissement_cumule
        return max(Decimal('0'), vnc.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def __str__(self):
        return f"{self.libelle} - {self.valeur_origine}€ sur {self.duree_amortissement} ans"

    class Meta:
        verbose_name = "Amortissement"
        verbose_name_plural = "Amortissements"


class VacanceLocative(models.Model):
    """Périodes de vacance locative."""
    MOTIF_CHOICES = [
        ('TRAVAUX', 'Travaux'),
        ('RECHERCHE', 'Recherche de locataire'),
        ('DELIBERE', 'Vacance délibérée'),
        ('AUTRE', 'Autre'),
    ]

    local = models.ForeignKey(Local, on_delete=models.CASCADE, related_name='vacances')
    date_debut = models.DateField(verbose_name="Début de vacance")
    date_fin = models.DateField(null=True, blank=True, verbose_name="Fin de vacance")
    motif = models.CharField(max_length=20, choices=MOTIF_CHOICES, default='RECHERCHE')
    notes = models.TextField(blank=True)

    @property
    def duree_jours(self):
        """Durée de la vacance en jours."""
        fin = self.date_fin or timezone.localdate()
        return (fin - self.date_debut).days

    def clean(self):
        """Deux vacances du même local ne peuvent pas se chevaucher."""
        if self.date_fin and self.date_debut and self.date_fin < self.date_debut:
            raise ValidationError({
                'date_fin': "La fin de vacance doit suivre son début."
            })

        if not self.local_id or not self.date_debut:
            return

        tres_lointain = date(9999, 12, 31)
        ma_fin = self.date_fin or tres_lointain

        chevauchements = VacanceLocative.objects.filter(
            local_id=self.local_id, date_debut__lte=ma_fin,
        ).filter(
            models.Q(date_fin__gte=self.date_debut) | models.Q(date_fin__isnull=True)
        )
        if self.pk:
            chevauchements = chevauchements.exclude(pk=self.pk)

        conflit = chevauchements.first()
        if conflit:
            raise ValidationError({
                'date_debut': (
                    f"Chevauchement avec la vacance du "
                    f"{conflit.date_debut.strftime('%d/%m/%Y')}."
                )
            })

    def __str__(self):
        fin_str = self.date_fin.strftime('%d/%m/%Y') if self.date_fin else 'en cours'
        return f"{self.local} - Vacance du {self.date_debut.strftime('%d/%m/%Y')} au {fin_str}"

    class Meta:
        verbose_name = "Vacance locative"
        verbose_name_plural = "Vacances locatives"
        ordering = ['-date_debut']


# =============================================================================
# Connexion de Claude (connecteur MCP, OAuth 2.1) — même principe que l'appli
# Menus famille : seules les empreintes des codes et jetons sont enregistrées.
# =============================================================================

class ClientOAuth(models.Model):
    """Application qui s'est enregistrée pour demander un accès (Claude)."""

    client_id = models.CharField(max_length=64, unique=True)
    nom = models.CharField(max_length=200, blank=True)
    redirect_uris = models.JSONField(default=list)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "application connectée"
        verbose_name_plural = "applications connectées"

    def __str__(self):
        return self.nom or self.client_id


class CodeOAuth(models.Model):
    """Code à usage unique, valable quelques minutes, échangé contre un jeton."""

    code_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(ClientOAuth, on_delete=models.CASCADE)
    utilisateur = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    redirect_uri = models.TextField()
    code_challenge = models.CharField(max_length=128)
    scope = models.CharField(max_length=200, blank=True)
    expire_le = models.DateTimeField()


class JetonOAuth(models.Model):
    """Accès de Claude au compte d'une personne. Supprimer la ligne = déconnecter Claude."""

    client = models.ForeignKey(ClientOAuth, on_delete=models.CASCADE, related_name="jetons")
    utilisateur = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    acces_hash = models.CharField(max_length=64, unique=True)
    acces_expire_le = models.DateTimeField()
    rafraichissement_hash = models.CharField(max_length=64, unique=True)
    rafraichissement_expire_le = models.DateTimeField()
    scope = models.CharField(max_length=200, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)
    utilise_le = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-cree_le"]
        verbose_name = "connexion de Claude"
        verbose_name_plural = "connexions de Claude"

    def __str__(self):
        return f"{self.client} → {self.utilisateur}"


# =============================================================================
# Réglages de l'application (page Réglages) : une seule ligne en base.
# Préférés au fichier .env : modifiables depuis l'application, sans redémarrage.
# =============================================================================

JOURS_SEMAINE = [(0, 'Lundi'), (1, 'Mardi'), (2, 'Mercredi'), (3, 'Jeudi'), (4, 'Vendredi'),
                 (5, 'Samedi'), (6, 'Dimanche')]

# Texte des e-mails de quittance, modifiable dans Réglages. Entre accolades :
# remplacé à l'envoi (voir core/envois.py).
MESSAGE_QUITTANCE = (
    "Bonjour {prenoms},\n\n"
    "Veuillez trouver ci-joint la quittance de loyer du {periode} pour le logement {logement}, "
    "d'un montant de {montant}.\n\n"
    "Bien cordialement,\n"
    "{signature}"
)


class Reglages(models.Model):
    sauvegarde_active = models.BooleanField(default=True, verbose_name="Sauvegarde automatique")
    sauvegarde_heure = models.TimeField(default=time(3, 0), verbose_name="Heure de la sauvegarde")
    sauvegarde_nombre_a_garder = models.PositiveSmallIntegerField(
        default=30, validators=[MinValueValidator(1), MaxValueValidator(365)],
        verbose_name="Nombre de sauvegardes gardées",
    )
    sauvegarde_allegee = models.BooleanField(
        default=True, verbose_name="Sauvegarde allégée",
        help_text="Ne recopie pas chaque nuit les justificatifs déjà présents, à l'identique, dans le "
                  "dossier d'archives d'un bien (ce dossier est sauvegardé par le NAS). La sauvegarde en "
                  "garde la liste, pour les remettre en place après une restauration.",
    )
    sauvegarde_derniere_tentative = models.DateTimeField(null=True, blank=True)
    sauvegarde_derniere_reussite = models.DateTimeField(null=True, blank=True)
    sauvegarde_dernier_message = models.TextField(blank=True)

    # E-mails (core/envois.py) : envoyés depuis la boîte Gmail de la personne.
    email_adresse = models.EmailField(blank=True, verbose_name="Adresse Gmail d'envoi")
    email_nom_expediteur = models.CharField(max_length=100, blank=True, verbose_name="Nom de l'expéditeur")
    # Mot de passe d'application, chiffré avec la clé secrète (envois.chiffrer).
    email_mot_de_passe = models.TextField(blank=True)
    email_serveur = models.CharField(max_length=100, default='smtp.gmail.com', verbose_name="Serveur d'envoi")
    email_port = models.PositiveIntegerField(default=587, verbose_name="Port")
    envois_heure = models.TimeField(default=time(8, 0), verbose_name="Heure des envois")
    quittances_jour = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(28)],
        verbose_name="Jour d'envoi des quittances", help_text="Jour du mois (1 à 28).")
    quittances_copie = models.BooleanField(default=True, verbose_name="Recevoir une copie cachée")
    quittances_archiver = models.BooleanField(default=True, verbose_name="Archiver les quittances envoyées")
    quittances_message = models.TextField(default=MESSAGE_QUITTANCE, verbose_name="Message des quittances")
    rappels_actifs = models.BooleanField(default=True, verbose_name="Récapitulatif hebdomadaire des rappels")
    rappels_jour = models.PositiveSmallIntegerField(default=0, choices=JOURS_SEMAINE, verbose_name="Jour des rappels")
    rappels_dernier_envoi = models.DateTimeField(null=True, blank=True)
    rappels_derniere_tentative = models.DateTimeField(null=True, blank=True)
    # Adresse publique de l'application (liens dans les e-mails), notée à la
    # visite de la page Réglages.
    adresse_publique = models.URLField(blank=True)

    # Point trimestriel au comptable (core/comptable.py).
    comptable_email = models.EmailField(blank=True, verbose_name="E-mail du comptable")
    comptable_nom = models.CharField(max_length=100, blank=True, verbose_name="Nom du comptable")
    point_comptable_dernier = models.CharField(
        max_length=7, blank=True, help_text="Dernier trimestre envoyé, ex. 2026-T3")

    class Meta:
        verbose_name = "Réglages"
        verbose_name_plural = "Réglages"

    def __str__(self):
        return "Réglages de l'application"

    @classmethod
    def charger(cls):
        """La ligne unique des réglages (créée avec les valeurs par défaut si besoin)."""
        reglages, _ = cls.objects.get_or_create(pk=1)
        return reglages



# =============================================================================
# Factures reçues : la « boîte de réception » remplie depuis le téléphone
# (page Factures), traitée ensuite par Claude avec le connecteur (core/pieces.py,
# outils lister_pieces_a_traiter, lire_piece, classer_facture).
# =============================================================================

class Fournisseur(models.Model):
    """Mémoire des fournisseurs : ce qu'on fait habituellement de leurs factures.

    Claude s'en sert pour classer une facture comme les précédentes. Un même
    fournisseur peut avoir une ligne par bien (ex. un contrat d'électricité par
    immeuble), reconnue grâce au numéro de client ou de contrat.
    """
    DESTINATION_CHOICES = [
        ('DEPENSE', 'Charge à répartir entre les locataires'),
        ('CHARGE_FISCALE', 'Charge déductible (non récupérable)'),
        ('LES_DEUX', 'Les deux'),
        ('COPROPRIETE', 'Relevé de copropriété'),
        ('ARCHIVE', 'Archivée seulement'),
    ]

    nom = models.CharField(max_length=200)
    reference = models.CharField(max_length=100, blank=True, verbose_name="N° de client ou de contrat")
    immeuble = models.ForeignKey(Immeuble, on_delete=models.CASCADE, null=True, blank=True,
                                 related_name='fournisseurs')
    destination = models.CharField(max_length=20, choices=DESTINATION_CHOICES, default='DEPENSE')
    cle_repartition = models.ForeignKey(CleRepartition, on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name='fournisseurs')
    type_charge_fiscale = models.CharField(max_length=30, choices=ChargeFiscale.TYPE_CHARGE_CHOICES,
                                           blank=True)
    libelle = models.CharField(max_length=200, blank=True, verbose_name="Libellé habituel")
    payee_compte_perso = models.BooleanField(default=False, verbose_name="Habituellement payée par le compte perso")
    type_archive = models.CharField(
        max_length=20, blank=True, choices=list(TYPES_ARCHIVE.items()), verbose_name="Dossier de rangement",
        help_text="Sous-dossier des archives (sous l'année) où ranger ses factures.")
    notes = models.TextField(blank=True)
    nombre_factures = models.PositiveIntegerField(default=0)
    derniere_facture = models.DateField(null=True, blank=True)

    class Meta:
        verbose_name = "Fournisseur"
        ordering = ['nom', 'reference']

    def __str__(self):
        return " - ".join(filter(None, [self.nom, self.reference, self.immeuble.nom if self.immeuble else '']))


class PieceRecue(models.Model):
    """Une facture (photo ou PDF) envoyée depuis le téléphone, en attente ou traitée."""
    STATUT_CHOICES = [
        ('A_TRAITER', 'À traiter'),
        ('TRAITEE', 'Traitée'),
        ('IGNOREE', 'Ignorée'),
    ]

    fichier = models.FileField(upload_to='justificatifs/%Y/')
    nom_origine = models.CharField(max_length=255)
    empreinte = models.CharField(max_length=64, db_index=True, help_text="SHA-256 : repère les envois en double")
    taille = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=300, blank=True, verbose_name="Note")
    recue_le = models.DateTimeField(auto_now_add=True)
    statut = models.CharField(max_length=20, choices=STATUT_CHOICES, default='A_TRAITER', db_index=True)
    traitee_le = models.DateTimeField(null=True, blank=True)
    resultat = models.TextField(blank=True, help_text="Ce qui a été fait de la pièce")
    immeuble = models.ForeignKey(Immeuble, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='pieces_recues')
    fournisseur = models.ForeignKey(Fournisseur, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name='pieces')
    depense = models.ForeignKey(Depense, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='pieces')
    charge_fiscale = models.ForeignKey(ChargeFiscale, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='pieces')
    chemin_archive = models.CharField(max_length=500, blank=True,
                                      help_text="Copie enregistrée dans les archives du NAS")
    # Renseignés au classement : rangent la pièce dans le bon trimestre (point comptable).
    date_document = models.DateField(null=True, blank=True, help_text="Date de la facture ou fin du relevé")
    montant = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    payee_compte_perso = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Pièce reçue"
        verbose_name_plural = "Pièces reçues"
        ordering = ['-recue_le']

    def __str__(self):
        return f"{self.nom_origine} ({self.get_statut_display()})"

    @property
    def est_pdf(self):
        return self.fichier.name.lower().endswith('.pdf')

    @property
    def est_texte(self):
        return self.fichier.name.lower().endswith('.csv')


def fichier_encore_utilise(nom, sauf=None):
    """Le fichier est-il encore utilisé par une pièce, une dépense ou une charge ?

    Une facture classée par Claude partage son fichier entre la pièce reçue, la
    dépense et la charge fiscale : on ne l'efface du disque que s'il ne sert
    plus à personne. « sauf » : l'objet en cours de suppression.
    """
    if not nom:
        return False
    for modele, champ in ((PieceRecue, 'fichier'), (Depense, 'justificatif'), (ChargeFiscale, 'justificatif'),
                          (ReleveCopropriete, 'justificatif')):
        requete = modele.objects.filter(**{champ: nom})
        if sauf is not None and isinstance(sauf, modele):
            requete = requete.exclude(pk=sauf.pk)
        if requete.exists():
            return True
    return False


class EnvoiEmail(models.Model):
    """Journal des e-mails envoyés (ou tentés) par l'application."""
    TYPE_CHOICES = [
        ('QUITTANCE', 'Quittance'),
        ('RAPPELS', 'Rappels'),
        ('TEST', 'Test'),
    ]

    cree_le = models.DateTimeField(auto_now_add=True)
    type_envoi = models.CharField(max_length=20, choices=TYPE_CHOICES)
    bail = models.ForeignKey(Bail, on_delete=models.SET_NULL, null=True, blank=True, related_name='envois')
    periode = models.DateField(null=True, blank=True, help_text="Début de la période (quittances)")
    destinataires = models.TextField(blank=True)
    sujet = models.CharField(max_length=300, blank=True)
    reussi = models.BooleanField(default=False)
    erreur = models.TextField(blank=True)
    automatique = models.BooleanField(default=False)
    chemin_archive = models.CharField(max_length=500, blank=True)

    class Meta:
        verbose_name = "Envoi d'e-mail"
        verbose_name_plural = "Envois d'e-mails"
        ordering = ['-cree_le']

    def __str__(self):
        return f"{self.get_type_envoi_display()} {self.sujet} ({'envoyé' if self.reussi else 'échec'})"


class DocumentGenere(models.Model):
    """Copie d'un document PDF fabriqué pour un bail (quittance, avis d'échéance, régularisation...).

    params garde la description qui a servi à le fabriquer (core/documents.py) :
    le document peut être refait à l'identique avec les données du moment
    (« Regénérer »). Un même document (même bail, même type, mêmes périodes ou
    dates : champ cle) n'existe qu'une fois : le refaire remplace la copie.
    """
    TYPE_CHOICES = [
        ('quittance', 'Quittance'),
        ('avis_echeance', "Avis d'échéance"),
        ('regularisation', 'Régularisation des charges'),
        ('revision_loyer', 'Révision du loyer'),
        ('solde_tout_compte', 'Solde de tout compte'),
    ]
    SOURCE_CHOICES = [
        ('APPLICATION', "Depuis l'application"),
        ('CLAUDE', 'Par Claude'),
        ('EMAIL', 'Envoyée par e-mail'),
    ]
    bail = models.ForeignKey(Bail, on_delete=models.CASCADE, related_name='documents_generes')
    type_document = models.CharField(max_length=30, choices=TYPE_CHOICES)
    cle = models.CharField(max_length=200)
    libelle = models.CharField(max_length=200)
    params = models.JSONField()
    resume = models.JSONField(default=dict, blank=True)
    fichier = models.FileField(upload_to='documents/%Y/')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='APPLICATION')
    cree_le = models.DateTimeField(auto_now_add=True)
    genere_le = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Document généré"
        verbose_name_plural = "Documents générés"
        ordering = ['-genere_le', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['bail', 'cle'], name='document_genere_unique'),
        ]

    def __str__(self):
        return f"{self.libelle} ({self.bail})"

    @property
    def montant_resume(self):
        """(intitulé, montant) le plus parlant du document, ou None."""
        resume = self.resume or {}
        try:
            if self.type_document in ('quittance', 'avis_echeance'):
                return ('Total', sum(Decimal(p['total']) for p in resume.get('periodes', [])))
            if self.type_document == 'regularisation':
                return ('Solde', Decimal(resume['solde']))
            if self.type_document == 'revision_loyer':
                return ('Nouveau loyer HC', Decimal(resume['nouveau_loyer_hc']))
            if self.type_document == 'solde_tout_compte':
                return ('À restituer', Decimal(resume['solde']))
        except (KeyError, ArithmeticError, TypeError, ValueError):
            pass
        return None


@receiver(post_delete, sender=DocumentGenere)
def _effacer_fichier_du_document(sender, instance, **kwargs):
    """Le fichier PDF n'appartient qu'à ce document : il part avec lui (même par cascade)."""
    if instance.fichier:
        instance.fichier.delete(save=False)
