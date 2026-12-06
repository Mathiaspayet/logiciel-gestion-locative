"""
Calculateurs pour la gestion de patrimoine immobilier.

Ce module contient les classes de calcul pour:
- PatrimoineCalculator: Valeur brute/nette, capital restant dû
- RentabiliteCalculator: Rendements brut/net, cash-flow
- FiscaliteCalculator: Bilan fiscal annuel
- RatiosCalculator: Taux d'endettement, taux de vacance
- CreditGenerator: Génération d'échéanciers de crédit
"""

from decimal import Decimal, ROUND_HALF_UP
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone


class ErreurEcheancier(ValueError):
    """L'échéancier ne peut pas être calculé (recalage impossible...) : message en français."""


# Garde-fou : après un recalage, un crédit peut finir un peu après la durée
# prévue, mais pas plus de 50 ans après.
MOIS_EN_PLUS_MAX = 600


class CreditGenerator:
    """Générateur d'échéancier pour les crédits immobiliers."""

    # Champs dont dépend l'échéancier : en modifier un impose de le recalculer.
    CHAMPS_ECHEANCIER = (
        'capital_emprunte', 'taux_interet', 'duree_mois',
        'date_debut', 'type_credit', 'assurance_mensuelle', 'mensualite_imposee',
    )

    def __init__(self, credit):
        self.credit = credit

    def generer_echeancier(self, recalages=None):
        """
        Calcule l'échéancier complet du crédit.
        Utilise Decimal pour éviter les erreurs d'arrondi sur 20+ ans.
        Retourne une liste de dictionnaires représentant chaque échéance.

        Crédit amortissable (mensualité = mensualité imposée, sinon calculée) :
        - jusqu'au premier recalage : intérêts = restant dû x taux / 12 (arrondi
          au centime), capital = mensualité - intérêts ; la dernière échéance
          (durée prévue) solde le capital ;
        - à l'échéance d'un recalage (RecalageCredit) : ses intérêts et son
          capital sont calculés de même, puis le restant dû est remplacé par
          celui de la banque (clé « recalage » : restant dû calculé et écart) ;
        - ensuite : même calcul, avec la mensualité du dernier recalage qui en
          indique une ; le crédit s'arrête quand le restant dû arrive à 0
          (dernière échéance ajustée), avant ou après la durée prévue.

        recalages : liste d'objets (date, capital_restant_du_reel,
        mensualite_hors_assurance) ; par défaut, les recalages du crédit en base.
        Lève ErreurEcheancier si un recalage ne peut pas s'appliquer.
        """
        TWO_PLACES = Decimal('0.01')
        echeancier = []
        capital = Decimal(str(self.credit.capital_emprunte))
        taux_annuel = Decimal(str(self.credit.taux_interet))
        taux_mensuel = taux_annuel / 100 / 12  # approché : ne sert qu'à la formule de la mensualité
        assurance = Decimal(str(self.credit.assurance_mensuelle))

        def interets_du_mois(restant):
            # Capital x taux exact, puis UNE division par 1200 : pas d'arrondi intermédiaire
            return (restant * taux_annuel / 1200).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        if self.credit.type_credit == 'IN_FINE':
            # Crédit in fine : intérêts mensuels, capital à la fin
            interets_mensuels = interets_du_mois(capital)
            for i in range(1, self.credit.duree_mois + 1):
                date_echeance = self.credit.date_debut + relativedelta(months=i)
                capital_rembourse = capital if i == self.credit.duree_mois else Decimal('0')
                capital_restant = capital if i < self.credit.duree_mois else Decimal('0')

                echeancier.append({
                    'numero_echeance': i,
                    'date_echeance': date_echeance,
                    'capital_rembourse': capital_rembourse.quantize(TWO_PLACES),
                    'interets': interets_mensuels,
                    'assurance': assurance.quantize(TWO_PLACES),
                    'capital_restant_du': capital_restant.quantize(TWO_PLACES),
                })
        else:
            echeancier = self._amortissable(capital, taux_mensuel, assurance.quantize(TWO_PLACES),
                                            interets_du_mois, recalages)

        return echeancier

    def _amortissable(self, capital, taux_mensuel, assurance, interets_du_mois, recalages):
        TWO_PLACES = Decimal('0.01')
        credit = self.credit
        n = credit.duree_mois
        if credit.mensualite_imposee:
            mensualite = Decimal(str(credit.mensualite_imposee))
        else:
            if taux_mensuel == 0:
                mensualite = capital / n
            else:
                mensualite = capital * (taux_mensuel * (1 + taux_mensuel) ** n) / ((1 + taux_mensuel) ** n - 1)
            mensualite = mensualite.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

        if recalages is None:
            recalages = list(credit.recalages.all()) if credit.pk else []
        recalages = sorted(recalages, key=lambda r: r.date)
        par_date = {r.date: r for r in recalages}
        if len(par_date) != len(recalages):
            raise ErreurEcheancier("Deux recalages ne peuvent pas avoir la même date.")
        premier = recalages[0].date if recalages else None

        echeancier = []
        capital_restant = capital
        appliques = 0
        i = 0
        while True:
            i += 1
            date_echeance = credit.date_debut + relativedelta(months=i)
            recale = premier is not None and date_echeance >= premier
            recalage = par_date.get(date_echeance)
            if recalage is not None and recalage.mensualite_hors_assurance:
                mensualite = Decimal(str(recalage.mensualite_hors_assurance))
            interets = interets_du_mois(capital_restant)
            capital_rembourse = mensualite - interets
            if not recale:
                # Calcul d'origine : la dernière échéance prévue (ou une échéance qui
                # dépasserait le restant dû) solde exactement le capital.
                if i == n or capital_rembourse > capital_restant:
                    capital_rembourse = capital_restant
            elif capital_rembourse >= capital_restant:
                capital_rembourse = capital_restant  # dernière échéance, ajustée
            capital_restant -= capital_rembourse
            ligne = {
                'numero_echeance': i,
                'date_echeance': date_echeance,
                'capital_rembourse': capital_rembourse.quantize(TWO_PLACES),
                'interets': interets,
                'assurance': assurance,
            }
            if recalage is not None:
                reel = Decimal(str(recalage.capital_restant_du_reel))
                ligne['recalage'] = {'capital_restant_du_calcule': capital_restant.quantize(TWO_PLACES),
                                     'ecart': (reel - capital_restant).quantize(TWO_PLACES)}
                capital_restant = reel
                appliques += 1
            ligne['capital_restant_du'] = capital_restant.quantize(TWO_PLACES)
            echeancier.append(ligne)

            reste_des_recalages = appliques < len(recalages)
            if reste_des_recalages and date_echeance >= recalages[appliques].date:
                # Le recalage attendu n'est tombé sur aucune échéance : on donne la plus proche.
                voulue = recalages[appliques].date
                precedente = credit.date_debut + relativedelta(months=i - 1)
                voisine = precedente if i > 1 and (voulue - precedente) < (date_echeance - voulue) else date_echeance
                raise ErreurEcheancier(
                    f"Le {voulue:%d/%m/%Y} n'est pas une date d'échéance du crédit "
                    f"(échéance la plus proche : {voisine:%d/%m/%Y}).")
            fini = (i >= n and not recale) or (recale and capital_restant <= 0)
            if fini:
                if reste_des_recalages:
                    prochain = recalages[appliques].date
                    raise ErreurEcheancier(
                        f"Le recalage du {prochain:%d/%m/%Y} tombe après la dernière échéance du crédit "
                        f"({date_echeance:%d/%m/%Y}).")
                break
            if recale and recalage is None and not reste_des_recalages and capital_rembourse <= 0:
                raise ErreurEcheancier(
                    f"La mensualité de {mensualite} € ne couvre pas les intérêts ({interets} €) : "
                    "le crédit ne serait jamais remboursé. Vérifier la mensualité.")
            if i > n + MOIS_EN_PLUS_MAX:
                raise ErreurEcheancier("Le crédit ne se termine pas : vérifier les recalages et la mensualité.")
        return echeancier

    @staticmethod
    def suppression_recalage_impossible(recalage):
        """Message si l'échéancier ne tient plus sans ce recalage (ex. : un recalage
        suivant tomberait après la fin du crédit), sinon None."""
        credit = recalage.credit
        autres = [r for r in credit.recalages.all() if r.pk != recalage.pk]
        try:
            CreditGenerator(credit).generer_echeancier(recalages=autres)
        except ErreurEcheancier as erreur:
            return f"sans ce recalage, l'échéancier ne tient plus : {erreur}"
        return None

    @transaction.atomic
    def creer_echeances_en_base(self):
        """
        Génère et sauvegarde l'échéancier complet en base de données.
        Remplace l'ancien échéancier s'il existe, en conservant les échéances
        déjà marquées payées (même numéro d'échéance).
        Opération atomique : si bulk_create échoue, la suppression est annulée.
        """
        from .models import EcheanceCredit

        paiements = {
            numero: date_paiement
            for numero, date_paiement in self.credit.echeances.filter(payee=True)
            .values_list('numero_echeance', 'date_paiement')
        }

        # Supprimer les échéances existantes
        self.credit.echeances.all().delete()

        # Générer le nouvel échéancier
        echeancier = self.generer_echeancier()

        # Créer les objets en bulk
        echeances = [
            EcheanceCredit(
                credit=self.credit,
                numero_echeance=e['numero_echeance'],
                date_echeance=e['date_echeance'],
                capital_rembourse=e['capital_rembourse'],
                interets=e['interets'],
                assurance=e['assurance'],
                capital_restant_du=e['capital_restant_du'],
                payee=e['numero_echeance'] in paiements,
                date_paiement=paiements.get(e['numero_echeance']),
            )
            for e in echeancier
        ]

        EcheanceCredit.objects.bulk_create(echeances)
        return len(echeances)


class PatrimoineCalculator:
    """Calculs liés à la valeur du patrimoine immobilier."""

    @staticmethod
    def get_valeur_actuelle(immeuble):
        """
        Retourne la valeur actuelle de l'immeuble.
        Utilise la dernière estimation ou le prix d'achat par défaut.
        """
        derniere_estimation = immeuble.estimations.order_by('-date_estimation').first()
        if derniere_estimation:
            return derniere_estimation.valeur_estimee
        return immeuble.prix_achat or Decimal('0')

    @staticmethod
    def get_capital_restant_du(immeuble, target_date=None):
        """
        Calcule le capital restant dû total de tous les crédits de l'immeuble.
        """
        if target_date is None:
            target_date = timezone.localdate()

        total_crd = Decimal('0')
        for credit in immeuble.credits.all():
            total_crd += credit.get_capital_restant_du_at(target_date)
        return total_crd

    @staticmethod
    def get_valeur_nette(immeuble, target_date=None):
        """
        Calcule la valeur nette (valeur actuelle - capital restant dû).
        """
        valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
        crd = PatrimoineCalculator.get_capital_restant_du(immeuble, target_date)
        return valeur - crd

    @staticmethod
    def get_plus_value_latente(immeuble):
        """
        Calcule la plus-value latente (valeur actuelle - coût d'acquisition).
        """
        valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
        cout = immeuble.cout_total_acquisition if immeuble.prix_achat else Decimal('0')
        return valeur - cout

    @staticmethod
    def get_synthese_patrimoine(proprietaire):
        """
        Retourne une synthèse du patrimoine d'un propriétaire.
        """
        from .models import Immeuble

        immeubles = Immeuble.objects.filter(proprietaire=proprietaire)
        total_valeur = Decimal('0')
        total_crd = Decimal('0')
        total_acquisition = Decimal('0')

        details = []
        for immeuble in immeubles:
            valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble)
            crd = PatrimoineCalculator.get_capital_restant_du(immeuble)
            acquisition = immeuble.cout_total_acquisition if immeuble.prix_achat else Decimal('0')

            total_valeur += valeur
            total_crd += crd
            total_acquisition += acquisition

            details.append({
                'immeuble': immeuble,
                'valeur_actuelle': valeur,
                'capital_restant_du': crd,
                'valeur_nette': valeur - crd,
                'cout_acquisition': acquisition,
                'plus_value_latente': valeur - acquisition,
            })

        return {
            'total_valeur': total_valeur,
            'total_crd': total_crd,
            'total_valeur_nette': total_valeur - total_crd,
            'total_acquisition': total_acquisition,
            'plus_value_latente': total_valeur - total_acquisition,
            'details': details,
        }


class RentabiliteCalculator:
    """Calculs de rentabilité immobilière."""

    @staticmethod
    def _loyer_mensuel_equivalent(bail, tarif):
        """Loyer ramené au mois, quelle que soit la fréquence de paiement."""
        if bail.frequence_paiement == 'TRIMESTRIEL':
            return tarif.loyer_hc / 3
        return tarif.loyer_hc

    @staticmethod
    def get_loyers_annuels(immeuble, annee):
        """
        Calcule les loyers théoriques sur une année, au prorata des jours occupés.

        ATTENTION : il s'agit des loyers dus d'après les tarifications, pas des
        loyers encaissés. Les impayés ne sont pas déduits (l'application ne suit
        pas les encaissements).
        """
        from .calculators import BailCalculator

        total_loyers = Decimal('0')
        date_debut_annee = date(annee, 1, 1)
        date_fin_annee = date(annee, 12, 31)

        for local in immeuble.locaux.all():
            # Filtrage en Python : un .filter() ici annulerait le prefetch_related
            # des vues et relancerait une requete par local.
            for bail in local.baux.all():
                if bail.date_debut > date_fin_annee or (bail.date_fin and bail.date_fin < date_debut_annee):
                    continue
                # Même calcul que les quittances (périodes de paiement du bail, un
                # arrondi par période) ; un jour sans tarification compte pour zéro.
                loyers, _details = BailCalculator.calculer_du_sur_periode(
                    bail, date_debut_annee, date_fin_annee, champ='loyer_hc', strict=False)
                total_loyers += loyers

        return total_loyers.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @staticmethod
    def get_rendement_brut(immeuble, annee=None):
        """
        Calcule le rendement brut : Loyers annuels / Coût d'acquisition × 100
        """
        if not immeuble.prix_achat:
            return None

        if annee is None:
            annee = timezone.localdate().year

        loyers = RentabiliteCalculator.get_loyers_annuels(immeuble, annee)
        prix = immeuble.cout_total_acquisition

        if prix == 0:
            return None

        return float(loyers / prix * 100)

    @staticmethod
    def get_charges_annuelles(immeuble, annee, exclure_types=None):
        """
        Total des charges fiscales saisies pour une année (hors fonds de travaux de
        copropriété, qui n'est pas une charge de l'année).

        exclure_types permet d'écarter les types déjà calculés depuis l'échéancier
        de crédit, pour ne pas les compter deux fois.
        """
        charges = immeuble.charges_fiscales.filter(annee=annee).exclude(type_charge='FONDS_TRAVAUX')
        if exclure_types:
            charges = charges.exclude(type_charge__in=exclure_types)
        return charges.aggregate(total=Sum('montant'))['total'] or Decimal('0')

    @staticmethod
    def interets_du_credit(credit, annee):
        """Intérêts d'un crédit pour une année : ceux de l'attestation fiscale de la
        banque s'ils ont été saisis (InteretsReelsCredit), sinon la somme des
        intérêts des échéances de l'année.

        Returns:
            (montant, source) avec source 'attestation' ou 'echeancier'.
        """
        # Parcours en Python : profite d'un éventuel prefetch_related('credits__interets_reels').
        for reel in credit.interets_reels.all():
            if reel.annee == annee:
                return reel.montant, 'attestation'
        interets = credit.echeances.filter(
            date_echeance__gte=date(annee, 1, 1),
            date_echeance__lte=date(annee, 12, 31),
        ).aggregate(total=Sum('interets'))['total'] or Decimal('0')
        return interets, 'echeancier'

    @staticmethod
    def get_interets_annuels(immeuble, annee):
        """
        Total des intérêts payés sur une année pour tous les crédits (attestation
        fiscale de la banque si elle a été saisie, sinon échéancier).
        """
        return sum((RentabiliteCalculator.interets_du_credit(credit, annee)[0]
                    for credit in immeuble.credits.all()), Decimal('0'))

    @staticmethod
    def get_assurance_emprunt_annuelle(immeuble, annee):
        """Total des primes d'assurance emprunteur d'une année (échéanciers)."""
        total = Decimal('0')
        date_debut = date(annee, 1, 1)
        date_fin = date(annee, 12, 31)

        for credit in immeuble.credits.all():
            assurance = credit.echeances.filter(
                date_echeance__gte=date_debut,
                date_echeance__lte=date_fin
            ).aggregate(total=Sum('assurance'))['total'] or Decimal('0')
            total += assurance

        return total

    @staticmethod
    def get_rendement_net(immeuble, annee=None):
        """
        Calcule le rendement net :
        (Loyers - Charges - Intérêts) / Coût d'acquisition × 100
        """
        if not immeuble.prix_achat:
            return None

        if annee is None:
            annee = timezone.localdate().year

        bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)
        prix = immeuble.cout_total_acquisition

        if prix == 0:
            return None

        resultat = bilan['resultat']['resultat_foncier']
        return float(resultat / prix * 100)

    @staticmethod
    def get_loyers_mensuels_en_cours(immeuble, target_date=None):
        """Loyers HC ramenés au mois des baux en cours (Bail.est_en_cours)."""
        if target_date is None:
            target_date = timezone.localdate()
        total_loyers = Decimal('0')
        for local in immeuble.locaux.all():
            bail = local.bail_en_cours(target_date)
            if bail:
                tarif = bail.get_tarification_at(target_date)
                if tarif:
                    total_loyers += RentabiliteCalculator._loyer_mensuel_equivalent(bail, tarif)
        return total_loyers

    @staticmethod
    def get_mensualites_en_cours(immeuble, target_date=None):
        """Mensualités (assurance comprise) des seuls prêts encore remboursés."""
        if target_date is None:
            target_date = timezone.localdate()
        return sum(
            (credit.mensualite for credit in immeuble.credits.all()
             if credit.est_en_cours(target_date)),
            Decimal('0'),
        )

    @staticmethod
    def get_cashflow_mensuel(immeuble):
        """
        Calcule le cash-flow mensuel : Loyers mensuels - Mensualités crédits
        (seuls les baux et les prêts en cours aujourd'hui sont comptés).
        """
        total_loyers = RentabiliteCalculator.get_loyers_mensuels_en_cours(immeuble)
        total_mensualites = RentabiliteCalculator.get_mensualites_en_cours(immeuble)

        return (total_loyers - total_mensualites).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    @staticmethod
    def get_synthese_rentabilite(immeuble, annee=None):
        """
        Synthèse complète de la rentabilité d'un immeuble.
        """
        if annee is None:
            annee = timezone.localdate().year

        return {
            'annee': annee,
            'loyers_annuels': RentabiliteCalculator.get_loyers_annuels(immeuble, annee),
            'charges_annuelles': RentabiliteCalculator.get_charges_annuelles(immeuble, annee),
            'interets_annuels': RentabiliteCalculator.get_interets_annuels(immeuble, annee),
            'rendement_brut': RentabiliteCalculator.get_rendement_brut(immeuble, annee),
            'rendement_net': RentabiliteCalculator.get_rendement_net(immeuble, annee),
            'cashflow_mensuel': RentabiliteCalculator.get_cashflow_mensuel(immeuble),
        }


class FiscaliteCalculator:
    """Calculs pour la déclaration fiscale."""

    # Types de charges déjà couverts par l'échéancier de crédit : les compter en
    # plus des montants calculés reviendrait à les déduire deux fois.
    TYPES_COUVERTS_PAR_ECHEANCIER = ('INTERETS', 'ASSURANCE_EMPRUNT')
    # Fonds de travaux de copropriété (loi Alur) : suivi à part, non déduit à son versement
    TYPES_NON_DEDUITS = ('FONDS_TRAVAUX',)

    @staticmethod
    def generer_bilan_fiscal(immeuble, annee):
        """
        Génère un bilan fiscal annuel pour un immeuble.
        Format adapté à la déclaration 2044 (revenus fonciers).

        Les intérêts et l'assurance emprunteur sont pris depuis l'échéancier des
        crédits quand il existe ; à défaut seulement, depuis les charges saisies
        à la main. Pour un crédit dont les intérêts réels de l'année ont été
        saisis (attestation fiscale de la banque), ce montant remplace les
        intérêts calculés ; l'assurance reste celle de l'échéancier.
        """
        loyers_bruts = RentabiliteCalculator.get_loyers_annuels(immeuble, annee)

        interets_par_credit = [RentabiliteCalculator.interets_du_credit(credit, annee)
                               for credit in immeuble.credits.all()]
        interets_echeancier = sum((montant for montant, _source in interets_par_credit), Decimal('0'))
        assurance_echeancier = RentabiliteCalculator.get_assurance_emprunt_annuelle(immeuble, annee)

        charges_saisies = immeuble.charges_fiscales.filter(annee=annee)

        # Repli : sans échéancier, on retient ce qui a été saisi manuellement.
        interets_saisis = charges_saisies.filter(type_charge='INTERETS').aggregate(
            total=Sum('montant'))['total'] or Decimal('0')
        assurance_saisie = charges_saisies.filter(type_charge='ASSURANCE_EMPRUNT').aggregate(
            total=Sum('montant'))['total'] or Decimal('0')

        interets_emprunts = interets_echeancier or interets_saisis
        assurance_emprunt = assurance_echeancier or assurance_saisie
        if not interets_echeancier:
            source_interets = 'saisie_manuelle'
        elif any(source == 'attestation' for _montant, source in interets_par_credit):
            # Au moins un crédit compté d'après l'attestation fiscale de la banque.
            source_interets = 'attestation'
        else:
            source_interets = 'echeancier'

        # Les autres charges, ventilées par type
        charges_par_type = {}
        fonds_travaux = charges_saisies.filter(
            type_charge__in=FiscaliteCalculator.TYPES_NON_DEDUITS
        ).aggregate(total=Sum('montant'))['total'] or Decimal('0')
        for charge in charges_saisies.exclude(
            type_charge__in=FiscaliteCalculator.TYPES_COUVERTS_PAR_ECHEANCIER + FiscaliteCalculator.TYPES_NON_DEDUITS
        ):
            libelle = charge.get_type_charge_display()
            charges_par_type[libelle] = charges_par_type.get(libelle, Decimal('0')) + charge.montant

        total_charges = sum(charges_par_type.values(), Decimal('0'))

        resultat_foncier = loyers_bruts - total_charges - interets_emprunts - assurance_emprunt

        return {
            'immeuble': immeuble,
            'annee': annee,
            'regime_fiscal': immeuble.get_regime_fiscal_display(),
            'revenus': {
                'loyers_bruts': loyers_bruts,
                'loyers_theoriques': True,
            },
            'charges': {
                'detail': charges_par_type,
                'total_charges_deductibles': total_charges,
                'interets_emprunts': interets_emprunts,
                'assurance_emprunt': assurance_emprunt,
                'source_interets': source_interets,
                # Versé au fonds de travaux de la copropriété : non compris dans les charges déductibles
                'fonds_travaux_non_deduit': fonds_travaux,
            },
            'resultat': {
                'total_charges': total_charges + interets_emprunts + assurance_emprunt,
                'resultat_foncier': resultat_foncier,
                'deficit_reportable': min(Decimal('0'), resultat_foncier),
            },
        }

    @staticmethod
    def generer_bilan_global(proprietaire, annee):
        """
        Génère un bilan fiscal global pour tous les immeubles d'un propriétaire.
        """
        from .models import Immeuble

        immeubles = Immeuble.objects.filter(proprietaire=proprietaire)
        bilans = []
        total_revenus = Decimal('0')
        total_charges = Decimal('0')
        total_resultat = Decimal('0')

        for immeuble in immeubles:
            bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)
            bilans.append(bilan)
            total_revenus += bilan['revenus']['loyers_bruts']
            total_charges += bilan['resultat']['total_charges']
            total_resultat += bilan['resultat']['resultat_foncier']

        return {
            'annee': annee,
            'proprietaire': proprietaire,
            'bilans_immeubles': bilans,
            'totaux': {
                'revenus_bruts': total_revenus,
                'charges_deductibles': total_charges,
                'resultat_foncier': total_resultat,
            },
        }


class RatiosCalculator:
    """Calculs de ratios et indicateurs."""

    @staticmethod
    def get_taux_endettement(proprietaire):
        """
        Calcule le taux d'endettement : Mensualités / Loyers × 100
        """
        from .models import Immeuble

        total_mensualites = Decimal('0')
        total_loyers = Decimal('0')

        for immeuble in Immeuble.objects.filter(proprietaire=proprietaire):
            total_mensualites += RentabiliteCalculator.get_mensualites_en_cours(immeuble)
            total_loyers += RentabiliteCalculator.get_loyers_mensuels_en_cours(immeuble)

        if total_loyers == 0:
            return None

        return float(total_mensualites / total_loyers * 100)

    @staticmethod
    def get_indicateurs_immeuble(immeuble, target_date=None):
        """
        Surface, prix au m², loyer au m², ratio d'endettement et multiplicateur.

        Les ratios utilisent les loyers hors charges des baux en cours et les
        mensualités des seuls prêts en cours, comme le cash-flow. Un indicateur
        incalculable (surface ou loyers nuls) vaut None, jamais 0.
        """
        surface = sum(
            (local.surface_m2 or Decimal('0') for local in immeuble.locaux.all()), Decimal('0')
        )
        valeur = PatrimoineCalculator.get_valeur_actuelle(immeuble) or None
        cout = immeuble.cout_total_acquisition if immeuble.prix_achat else None
        loyers_hc = RentabiliteCalculator.get_loyers_mensuels_en_cours(immeuble, target_date)
        mensualites = RentabiliteCalculator.get_mensualites_en_cours(immeuble, target_date)

        def ratio(numerateur, denominateur, facteur=1):
            if numerateur is None or not denominateur:
                return None
            return float(numerateur / denominateur * facteur)

        return {
            'surface_totale': surface,
            'prix_m2_achat': ratio(cout, surface),
            'prix_m2_actuel': ratio(valeur, surface),
            'loyer_m2_mensuel': ratio(loyers_hc, surface),
            'loyers_hc_mensuels': loyers_hc,
            'mensualites': mensualites,
            # Part des loyers HC absorbée par les mensualités de crédit
            'ratio_endettement': ratio(mensualites, loyers_hc, 100),
            # Nombre d'années de loyers HC pour atteindre la valeur du bien
            'multiplicateur': ratio(valeur, loyers_hc * 12),
        }

    @staticmethod
    def get_taux_vacance(immeuble, annee):
        """
        Calcule le taux de vacance : Jours vacants / 365 × 100
        """
        from .models import VacanceLocative

        date_debut_annee = date(annee, 1, 1)
        date_fin_annee = date(annee, 12, 31)
        # Année en cours : jusqu'à aujourd'hui seulement (une vacance en cours n'est
        # pas supposée durer jusqu'au 31 décembre).
        aujourd_hui = timezone.localdate()
        if date_debut_annee <= aujourd_hui < date_fin_annee:
            date_fin_annee = aujourd_hui
        total_jours_vacants = 0
        total_locaux = immeuble.locaux.count()

        if total_locaux == 0 or aujourd_hui < date_debut_annee:
            return 0

        for local in immeuble.locaux.all():
            vacances = VacanceLocative.objects.filter(
                local=local,
                date_debut__lte=date_fin_annee
            ).filter(
                Q(date_fin__isnull=True) | Q(date_fin__gte=date_debut_annee)
            )

            # Jours distincts : deux vacances qui se chevauchent ne comptent pas double
            jours_vacants = set()
            for vacance in vacances:
                debut = max(vacance.date_debut, date_debut_annee)
                fin = min(vacance.date_fin or date_fin_annee, date_fin_annee)
                jours_vacants.update(debut + timedelta(days=i) for i in range((fin - debut).days + 1))
            total_jours_vacants += len(jours_vacants)

        # Moyenne par local, sur la durée réellement écoulée de l'année
        jours_annee = (date_fin_annee - date_debut_annee).days + 1
        jours_vacants_moyen = total_jours_vacants / total_locaux
        return (jours_vacants_moyen / jours_annee) * 100

    @staticmethod
    def get_taux_occupation(immeuble, annee):
        """
        Calcule le taux d'occupation (100 - taux de vacance).
        """
        return 100 - RatiosCalculator.get_taux_vacance(immeuble, annee)

    @staticmethod
    def get_synthese_ratios(proprietaire, annee=None):
        """
        Synthèse des ratios pour un propriétaire.
        """
        from .models import Immeuble

        if annee is None:
            annee = timezone.localdate().year

        immeubles = Immeuble.objects.filter(proprietaire=proprietaire)
        ratios_par_immeuble = []

        for immeuble in immeubles:
            ratios_par_immeuble.append({
                'immeuble': immeuble,
                'taux_vacance': RatiosCalculator.get_taux_vacance(immeuble, annee),
                'taux_occupation': RatiosCalculator.get_taux_occupation(immeuble, annee),
                'cashflow': RentabiliteCalculator.get_cashflow_mensuel(immeuble),
            })

        return {
            'annee': annee,
            'taux_endettement': RatiosCalculator.get_taux_endettement(proprietaire),
            'details': ratios_par_immeuble,
        }
