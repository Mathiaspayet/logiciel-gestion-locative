"""
Tests de non-regression pour les calculs financiers et la securite.

Chaque test porte la reference du constat d'audit qu'il verrouille (C-01, E-03...).
"""
import datetime
import tarfile
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.core.exceptions import ValidationError
from django.utils import timezone

from core.models import (
    Proprietaire, Immeuble, Local, Bail, BailTarification, Occupant,
    CleRepartition, QuotePart, Depense, Consommation, Regularisation,
    CreditImmobilier, ChargeFiscale, VacanceLocative, EstimationValeur, Amortissement,
    DocumentGenere, ReleveCopropriete, RecalageCredit,
)
from core.calculators import BailCalculator
from core.exceptions import InvalidPeriodError, TarificationNotFoundError
from core.patrimoine_calculators import (
    CreditGenerator, FiscaliteCalculator, RentabiliteCalculator, RatiosCalculator,
)


# Les tests ne doivent rien écrire dans le dossier media/ du projet (copies des
# documents générés, justificatifs...) : un dossier temporaire le remplace.
_MEDIA_DES_TESTS = None


def setUpModule():
    global _MEDIA_DES_TESTS
    dossier = tempfile.mkdtemp(prefix="media-tests-")
    _MEDIA_DES_TESTS = (dossier, override_settings(MEDIA_ROOT=dossier))
    _MEDIA_DES_TESTS[1].enable()


def tearDownModule():
    import shutil
    dossier, reglage = _MEDIA_DES_TESTS
    reglage.disable()
    shutil.rmtree(dossier, ignore_errors=True)


class BaseFixture(TestCase):
    """Jeu de donnees minimal partage."""

    def setUp(self):
        self.proprietaire = Proprietaire.objects.create(
            nom="Dupont", adresse="1 rue A", ville="Lyon", code_postal="69001"
        )
        self.immeuble = Immeuble.objects.create(
            proprietaire=self.proprietaire, nom="Residence A", adresse="1 rue A",
            ville="Lyon", code_postal="69001",
            prix_achat=Decimal("200000"), date_achat=date(2020, 1, 1),
            frais_notaire=Decimal("15000"), frais_agence=Decimal("5000"),
        )
        self.local = Local.objects.create(
            immeuble=self.immeuble, numero_porte="1", surface_m2=Decimal("50")
        )


class ProvisionsMensuellesTests(BaseFixture):
    """C-01 / C-02 : lecture de la tarification au jour de presence, pas au 1er du mois."""

    def test_bail_demarrant_en_cours_de_mois(self):
        """C-01 : un bail entre le 15 ne doit pas faire echouer la regularisation."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 3, 15))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 3, 15),
            loyer_hc=Decimal("500"), charges=Decimal("100"),
        )

        total, details = BailCalculator.calculer_provisions_mensuelles(
            bail, date(2024, 1, 1), date(2024, 12, 31)
        )

        # Mars : 17 jours sur 31, puis 9 mois pleins a 100 EUR.
        attendu = (Decimal("100") * 17 / 31).quantize(Decimal("0.01")) + Decimal("900")
        self.assertEqual(total, attendu)

    def test_changement_de_tarif_en_cours_de_mois(self):
        """C-02 : le mois de bascule est proratise entre les deux tarifs."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 6, 14),
            loyer_hc=Decimal("500"), charges=Decimal("100"),
        )
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 6, 15),
            loyer_hc=Decimal("600"), charges=Decimal("200"),
        )

        total, details = BailCalculator.calculer_provisions_mensuelles(
            bail, date(2024, 6, 1), date(2024, 6, 30)
        )

        # Un seul arrondi pour le mois, comme sur la quittance : (100 x 14 + 200 x 16) / 30 = 153,33
        # (et non 46,67 + 106,67 = 153,34 : un centime de plus que ce que la quittance a demandé).
        self.assertEqual(total, Decimal("153.33"))
        self.assertEqual(total, BailCalculator.calculer_montants_periode(bail, date(2024, 6, 1))['charges'])

    def test_total_est_un_decimal(self):
        """E-04 : l'argent ne circule plus en float."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1),
            loyer_hc=Decimal("500"), charges=Decimal("100"),
        )
        total, _ = BailCalculator.calculer_provisions_mensuelles(
            bail, date(2024, 1, 1), date(2024, 1, 31)
        )
        self.assertIsInstance(total, Decimal)
        self.assertEqual(total, Decimal("100.00"))

    def test_bail_trimestriel_compte_une_fois_par_trimestre(self):
        """Bail trimestriel : les charges de la tarification sont celles d'un trimestre (pas d'un mois)."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1), frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1),
            loyer_hc=Decimal("3000"), charges=Decimal("300"),
        )
        total, details = BailCalculator.calculer_provisions_mensuelles(bail, date(2024, 1, 1), date(2024, 12, 31))
        self.assertEqual(total, Decimal("1200"))  # 4 trimestres, et non 12 fois 300
        self.assertEqual(len(details), 4)
        self.assertTrue(details[0].startswith("Trimestre 01/2024-03/2024 : Trimestre complet"))

    def test_bail_trimestriel_entre_en_cours_de_trimestre(self):
        """Trimestres comptés depuis le mois d'entrée ; trimestre à cheval sur deux années au prorata."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 2, 15), frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 2, 15),
            loyer_hc=Decimal("3000"), charges=Decimal("300"),
        )
        total, _ = BailCalculator.calculer_provisions_mensuelles(bail, date(2024, 1, 1), date(2024, 12, 31))
        # Fév.-avr. (90 j) : 76 jours ; mai-juil. et août-oct. complets ; nov.-janv. (92 j) : 61 jours en 2024
        attendu = ((Decimal("300") * 76 / 90).quantize(Decimal("0.01")) + Decimal("600")
                   + (Decimal("300") * 61 / 92).quantize(Decimal("0.01")))
        self.assertEqual(total, attendu)

    def test_mois_complet_hors_periode_de_bail(self):
        """Un bail termine ne genere pas de provisions apres sa date de fin."""
        bail = Bail.objects.create(
            local=self.local, date_debut=date(2024, 1, 1), date_fin=date(2024, 2, 29)
        )
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1),
            loyer_hc=Decimal("500"), charges=Decimal("100"),
        )
        total, _ = BailCalculator.calculer_provisions_mensuelles(
            bail, date(2024, 1, 1), date(2024, 12, 31)
        )
        self.assertEqual(total, Decimal("200.00"))


class BilanFiscalTests(BaseFixture):
    """C-03 : pas de double comptage des interets d'emprunt."""

    def setUp(self):
        super().setUp()
        self.credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="Banque", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2.0"), duree_mois=240, date_debut=date(2024, 1, 1),
            assurance_mensuelle=Decimal("20"),
        )
        CreditGenerator(self.credit).creer_echeances_en_base()

    def test_interets_saisis_non_cumules_avec_echeancier(self):
        ChargeFiscale.objects.create(
            immeuble=self.immeuble, type_charge='INTERETS', annee=2024, montant=Decimal("1980")
        )
        ChargeFiscale.objects.create(
            immeuble=self.immeuble, type_charge='TAXE_FONCIERE', annee=2024, montant=Decimal("800")
        )

        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2024)

        interets_echeancier = RentabiliteCalculator.get_interets_annuels(self.immeuble, 2024)
        # Seule la taxe fonciere reste dans les charges saisies.
        self.assertEqual(bilan['charges']['total_charges_deductibles'], Decimal("800"))
        self.assertEqual(bilan['charges']['interets_emprunts'], interets_echeancier)
        self.assertEqual(
            bilan['resultat']['total_charges'],
            Decimal("800") + interets_echeancier + bilan['charges']['assurance_emprunt'],
        )

    def test_repli_sur_les_charges_saisies_sans_echeancier(self):
        """Sans echeancier, les interets saisis a la main restent pris en compte."""
        self.credit.echeances.all().delete()
        ChargeFiscale.objects.create(
            immeuble=self.immeuble, type_charge='INTERETS', annee=2024, montant=Decimal("1980")
        )

        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2024)

        self.assertEqual(bilan['charges']['interets_emprunts'], Decimal("1980"))
        self.assertEqual(bilan['resultat']['total_charges'], Decimal("1980"))


class CoutAcquisitionTests(BaseFixture):
    """E-03 : le prix d'achat est hors frais, les frais s'ajoutent une seule fois."""

    def test_cout_total(self):
        self.assertEqual(self.immeuble.cout_total_acquisition, Decimal("220000"))

    def test_libelle_sans_ambiguite(self):
        champ = Immeuble._meta.get_field('prix_achat')
        self.assertIn("hors frais", champ.verbose_name.lower())


class CreditTests(BaseFixture):
    """E-01 : pas de credit sans echeancier."""

    def test_duree_nulle_refusee(self):
        credit = CreditImmobilier(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("1000"),
            taux_interet=Decimal("2"), duree_mois=0, date_debut=date(2024, 1, 1),
        )
        with self.assertRaises(ValidationError):
            credit.full_clean()

    def test_mensualite_est_un_decimal(self):
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2"), duree_mois=240, date_debut=date(2024, 1, 1),
            assurance_mensuelle=Decimal("20"),
        )
        self.assertIsInstance(credit.mensualite, Decimal)
        self.assertIsInstance(credit.capital_restant_du, Decimal)

    def test_echeancier_solde_le_capital(self):
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2"), duree_mois=120, date_debut=date(2024, 1, 1),
        )
        echeancier = CreditGenerator(credit).generer_echeancier()
        total_capital = sum(e['capital_rembourse'] for e in echeancier)
        self.assertEqual(total_capital, Decimal("100000.00"))
        self.assertEqual(echeancier[-1]['capital_restant_du'], Decimal("0.00"))


class ModelValidationTests(BaseFixture):
    """M-09 : validations metier manquantes."""

    def test_consommation_index_decroissant_refuse(self):
        cle = CleRepartition.objects.create(
            immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION',
            prix_unitaire=Decimal("3.50"),
        )
        conso = Consommation(
            local=self.local, cle_repartition=cle, date_releve=date(2024, 6, 30),
            index_debut=Decimal("100"), index_fin=Decimal("90"),
        )
        with self.assertRaises(ValidationError):
            conso.full_clean()

    def test_vacances_qui_se_chevauchent_refusees(self):
        VacanceLocative.objects.create(
            local=self.local, date_debut=date(2024, 1, 1), date_fin=date(2024, 3, 31)
        )
        doublon = VacanceLocative(
            local=self.local, date_debut=date(2024, 3, 1), date_fin=date(2024, 4, 30)
        )
        with self.assertRaises(ValidationError):
            doublon.full_clean()

    def test_regularisation_unique_par_periode(self):
        """E-02 : une meme periode ne peut pas etre enregistree deux fois."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        Regularisation.objects.create(
            bail=bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 12, 31),
            montant_reel=Decimal("1200"), montant_provisions=Decimal("1000"),
            solde=Decimal("200"),
        )
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Regularisation.objects.create(
                    bail=bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 12, 31),
                    montant_reel=Decimal("1300"), montant_provisions=Decimal("1000"),
                    solde=Decimal("300"),
                )


class SecuriteTests(BaseFixture):
    """C-04 / C-05 / M-04 : surface web."""

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()  # compteur de tentatives de connexion remis a zero
        self.user = User.objects.create_user('testuser', password='motdepasse-solide-1')
        self.client = Client()

    def test_redirection_externe_refusee(self):
        """C-05 : ?next= vers un domaine tiers ne doit pas etre suivi."""
        reponse = self.client.post(
            '/app/login/?next=https://example.com/phishing',
            {'username': 'testuser', 'password': 'motdepasse-solide-1'},
        )
        self.assertEqual(reponse.status_code, 302)
        self.assertNotIn('example.com', reponse['Location'])

    def test_redirection_interne_conservee(self):
        reponse = self.client.post(
            '/app/login/?next=/app/patrimoine/',
            {'username': 'testuser', 'password': 'motdepasse-solide-1'},
        )
        self.assertEqual(reponse['Location'], '/app/patrimoine/')

    def test_nom_immeuble_non_injecte_dans_le_script(self):
        """C-04 : XSS stocke via le nom d'un immeuble."""
        charge_utile = '</script><img src=x onerror=alert(1)>'
        self.immeuble.nom = charge_utile
        self.immeuble.save()

        self.client.force_login(self.user)
        html = self.client.get('/app/patrimoine/').content.decode()

        self.assertNotIn(charge_utile, html)
        self.assertIn('\\u003C/script\\u003E', html.replace('\\u003c', '\\u003C'))

    def test_tentatives_de_connexion_limitees(self):
        """M-04 : la 6e tentative echouee est bloquee."""
        for _ in range(5):
            self.client.post('/app/login/', {'username': 'testuser', 'password': 'faux'})

        reponse = self.client.post(
            '/app/login/', {'username': 'testuser', 'password': 'motdepasse-solide-1'}
        )
        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "Trop de tentatives", status_code=200)


class PerformanceTests(BaseFixture):
    """M-01 : le tableau de bord ne doit plus exploser en requetes."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('perf', password='motdepasse-solide-1')
        for i in range(3):
            immeuble = Immeuble.objects.create(
                proprietaire=self.proprietaire, nom=f"Immeuble {i}", adresse="a",
                ville="Lyon", code_postal="69001", prix_achat=Decimal("200000"),
                date_achat=date(2020, 1, 1),
            )
            for j in range(4):
                local = Local.objects.create(
                    immeuble=immeuble, numero_porte=str(j), surface_m2=Decimal("50")
                )
                bail = Bail.objects.create(local=local, date_debut=date(2020, 1, 1))
                BailTarification.objects.create(
                    bail=bail, date_debut=date(2020, 1, 1),
                    loyer_hc=Decimal("500"), charges=Decimal("100"),
                )

    def test_dashboard_sous_cent_requetes(self):
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as requetes:
            reponse = self.client.get('/app/')
        self.assertEqual(reponse.status_code, 200)
        self.assertLess(
            len(requetes), 100,
            f"Le dashboard execute {len(requetes)} requetes SQL",
        )

    def test_loyer_ttc_ne_requete_qu_une_fois(self):
        bail = Bail.objects.filter(tarifications__isnull=False).first()
        bail = Bail.objects.get(pk=bail.pk)
        with CaptureQueriesContext(connection) as requetes:
            _ = bail.loyer_ttc
        self.assertLessEqual(len(requetes), 1)


class FiltresTests(TestCase):
    """M-08 : une valeur absente ne doit pas s'afficher comme un montant nul."""

    def test_euro_valeur_absente(self):
        from core.templatetags.app_filters import euro
        self.assertEqual(euro(None), "\u2014")
        self.assertEqual(euro("abc"), "\u2014")

    def test_euro_valeur_nulle(self):
        from core.templatetags.app_filters import euro
        self.assertEqual(euro(0), "0,00 \u20ac")


class GenerationPdfTests(BaseFixture):
    """Fumigation : les PDF doivent toujours se generer apres le passage en Decimal."""

    def setUp(self):
        super().setUp()
        self.bail = Bail.objects.create(
            local=self.local, date_debut=date(2024, 1, 1), depot_garantie=Decimal("900"),
        )
        BailTarification.objects.create(
            bail=self.bail, date_debut=date(2024, 1, 1),
            loyer_hc=Decimal("500"), charges=Decimal("100"), taxes=Decimal("10"),
            indice_reference=Decimal("143.46"), trimestre_reference="T1 2024",
        )
        Occupant.objects.create(
            bail=self.bail, nom="Martin", prenom="Claire", role='LOCATAIRE'
        )
        self.cle = CleRepartition.objects.create(
            immeuble=self.immeuble, nom="Charges generales", mode_repartition='TANTIEMES'
        )
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("500"))
        Depense.objects.create(
            immeuble=self.immeuble, cle_repartition=self.cle, date=date(2024, 5, 15),
            libelle="Facture EDF", montant=Decimal("1200"),
            date_debut=date(2024, 1, 1), date_fin=date(2024, 12, 31),
        )

    def _generateur(self):
        from core.pdf_generator import PDFGenerator
        return PDFGenerator(self.bail)

    def test_quittance(self):
        pdf = self._generateur().generer_quittance(['2024-03-01'])
        self.assertTrue(pdf.startswith(b'%PDF'))

    def test_avis_echeance(self):
        pdf = self._generateur().generer_avis_echeance(['2024-03-01'])
        self.assertTrue(pdf.startswith(b'%PDF'))

    def test_regularisation_et_non_duplication(self):
        """E-02 : regenerer le meme decompte met a jour au lieu d'empiler."""
        pdf = self._generateur().generer_regularisation('2024-01-01', '2024-12-31', True)
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertEqual(Regularisation.objects.count(), 1)

        self._generateur().generer_regularisation('2024-01-01', '2024-12-31', True)
        self.assertEqual(Regularisation.objects.count(), 1)

        regul = Regularisation.objects.get()
        # Quote-part unique : la totalite de la depense revient au local.
        self.assertEqual(regul.montant_reel, Decimal("1200.00"))
        # Provisions versees : 12 x 100 sur charges + 12 x 10 sur taxes
        self.assertEqual(regul.montant_provisions, Decimal("1320.00"))
        self.assertEqual(regul.solde, Decimal("-120.00"))

    def test_regularisation_deduit_les_provisions_sur_taxes(self):
        """Bail trimestriel avec acompte de taxe foncière : les deux acomptes sont déduits."""
        bail = Bail.objects.create(local=self.local, date_debut=date(2025, 1, 1), frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(bail=bail, date_debut=date(2025, 1, 1), loyer_hc=Decimal("3000"),
                                        charges=Decimal("300"), taxes=Decimal("250"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 6, 1),
                               libelle="Entretien", montant=Decimal("1300"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 10, 15),
                               libelle="Taxe fonciere 2025", montant=Decimal("1100"))
        from core.pdf_generator import PDFGenerator
        generateur = PDFGenerator(bail)
        generateur.generer_regularisation('2025-01-01', '2025-12-31', False)
        resultat = generateur.resultat_regularisation
        self.assertEqual(resultat['provisions_charges'], Decimal("1200.00"))  # 4 x 300
        self.assertEqual(resultat['provisions_taxes'], Decimal("1000.00"))    # 4 x 250
        self.assertEqual(resultat['provisions'], Decimal("2200.00"))
        self.assertEqual(resultat['total_reel'], Decimal("2400.00"))
        self.assertEqual(resultat['solde'], Decimal("200.00"))

    def test_regularisation_signale_consommation_sans_prix(self):
        """E-05 : un releve non valorisable doit etre signale, pas ignore."""
        cle_eau = CleRepartition.objects.create(
            immeuble=self.immeuble, nom="Eau froide", mode_repartition='CONSOMMATION',
        )
        Consommation.objects.create(
            local=self.local, cle_repartition=cle_eau, date_releve=date(2024, 6, 30),
            index_debut=Decimal("100"), index_fin=Decimal("150"),
        )
        with self.assertLogs('core.pdf_generator', level='WARNING') as journal:
            self._generateur().generer_regularisation('2024-01-01', '2024-12-31', False)
        self.assertTrue(any("NON FACTURE" in ligne for ligne in journal.output))

    def test_solde_tout_compte(self):
        pdf = self._generateur().generer_solde_tout_compte(
            date(2024, 6, 15), "PAYE", Decimal("150"), "Retenue menage"
        )
        self.assertTrue(pdf.startswith(b'%PDF'))

    def test_revision_loyer(self):
        pdf = self._generateur().generer_revision_loyer(
            145.47, "T1 2025", date(2025, 1, 1)
        )
        self.assertTrue(pdf.startswith(b'%PDF'))


class ToutesLesPagesTests(TestCase):
    """Fumigation : chaque page doit repondre, y compris apres le passage en Decimal.

    C'est ce test qui a rattrape les melanges Decimal/float dans les vues de
    presentation (tableau de bord immeuble, admin des credits).
    """

    def setUp(self):
        self.user = User.objects.create_superuser('admin', 'a@b.c', 'motdepasse-solide-1')
        self.proprietaire = Proprietaire.objects.create(
            nom="P", adresse="a", ville="Lyon", code_postal="69001"
        )
        self.immeuble = Immeuble.objects.create(
            proprietaire=self.proprietaire, nom="I", adresse="a", ville="Lyon",
            code_postal="69001", prix_achat=Decimal("200000"), date_achat=date(2020, 1, 1),
            frais_notaire=Decimal("15000"),
        )
        self.local = Local.objects.create(
            immeuble=self.immeuble, numero_porte="1", surface_m2=Decimal("50")
        )
        self.bail = Bail.objects.create(
            local=self.local, date_debut=date(2022, 1, 1), depot_garantie=Decimal("900")
        )
        BailTarification.objects.create(
            bail=self.bail, date_debut=date(2022, 1, 1), loyer_hc=Decimal("500"),
            charges=Decimal("100"), taxes=Decimal("5"),
            indice_reference=Decimal("143.46"), trimestre_reference="T1 2024",
        )
        Occupant.objects.create(bail=self.bail, nom="M", prenom="C", role='LOCATAIRE')
        self.cle = CleRepartition.objects.create(
            immeuble=self.immeuble, nom="Generales", mode_repartition='TANTIEMES'
        )
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("500"))
        Depense.objects.create(
            immeuble=self.immeuble, cle_repartition=self.cle, date=date(2024, 5, 1),
            libelle="EDF", montant=Decimal("1200"),
        )
        self.credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2"), duree_mois=240, date_debut=date(2022, 1, 1),
            assurance_mensuelle=Decimal("20"),
        )
        CreditGenerator(self.credit).creer_echeances_en_base()
        EstimationValeur.objects.create(
            immeuble=self.immeuble, date_estimation=date(2024, 1, 1),
            valeur_estimee=Decimal("240000"),
        )
        ChargeFiscale.objects.create(
            immeuble=self.immeuble, type_charge='TAXE_FONCIERE', annee=2024,
            montant=Decimal("800"),
        )
        self.client.force_login(self.user)

    def _urls(self):
        i, l, b, c, cr = (
            self.immeuble.pk, self.local.pk, self.bail.pk, self.cle.pk, self.credit.pk
        )
        urls = [
            '/app/', '/app/patrimoine/', '/app/depenses/ajouter/',
            f'/app/immeubles/{i}/', f'/app/baux/{b}/', f'/app/immeubles/{i}/fiscal/',
            f'/app/cles/{c}/',
            '/app/immeubles/creer/', f'/app/immeubles/{i}/modifier/',
            f'/app/immeubles/{i}/supprimer/', f'/app/immeubles/{i}/locaux/creer/',
            f'/app/locaux/{l}/modifier/', f'/app/locaux/{l}/baux/creer/',
            f'/app/baux/{b}/modifier/', f'/app/baux/{b}/tarifications/creer/',
            f'/app/baux/{b}/occupants/creer/', f'/app/immeubles/{i}/estimations/creer/',
            f'/app/immeubles/{i}/credits/creer/', f'/app/credits/{cr}/modifier/',
            f'/app/immeubles/{i}/depenses/creer/', f'/app/immeubles/{i}/cles/creer/',
            f'/app/cles/{c}/quotesparts/creer/', f'/app/immeubles/{i}/consommations/creer/',
            f'/app/baux/{b}/regularisations/creer/', f'/app/baux/{b}/ajustements/creer/',
            f'/api/quittance/{b}/',
            f'/api/avis_echeance/{b}/', f'/api/regularisation/{b}/',
            f'/api/solde_tout_compte/{b}/',
        ]
        urls += [
            '/app/proprietaires/', '/app/proprietaires/creer/', '/app/compte/mot-de-passe/',
            f'/app/credits/{cr}/', f'/app/baux/{b}/supprimer/',
            f'/app/immeubles/{i}/charges-fiscales/creer/', f'/app/immeubles/{i}/amortissements/creer/',
            f'/app/immeubles/{i}/vacances/creer/',
            f'/app/tarifications/{self.bail.tarifications.first().pk}/modifier/',
        ]
        urls += [f'/app/immeubles/{i}/tab/{t}/'
                 for t in ('general', 'locaux', 'charges', 'finances', 'estimations', 'consommations')]
        urls += [f'/app/baux/{b}/tab/{t}/'
                 for t in ('info', 'occupants', 'regularisations', 'documents')]
        return urls

    def test_toutes_les_pages_repondent(self):
        echecs = []
        for url in self._urls():
            try:
                reponse = self.client.get(url)
                if reponse.status_code >= 400:
                    echecs.append(f"{url} -> HTTP {reponse.status_code}")
            except Exception as erreur:
                echecs.append(f"{url} -> {type(erreur).__name__}: {erreur}")
        self.assertEqual(echecs, [], "Pages en erreur :\n" + "\n".join(echecs))

    def test_assistant_credit_refuse_une_duree_nulle(self):
        """E-01 : aucun credit orphelin ne doit rester en base."""
        avant = CreditImmobilier.objects.count()
        self.client.post(f'/app/immeubles/{self.immeuble.pk}/credits/creer/', {
            'nom_banque': 'Test', 'date_debut': '2024-01-01', 'type_credit': 'AMORTISSABLE',
            'capital_emprunte': '100000', 'taux_interet': '2', 'duree_mois': '0',
            'assurance_mensuelle': '0',
        })
        self.assertEqual(CreditImmobilier.objects.count(), avant)

    def test_assistant_credit_genere_l_echeancier(self):
        self.client.post(f'/app/immeubles/{self.immeuble.pk}/credits/creer/', {
            'nom_banque': 'Nouvelle banque', 'date_debut': '2024-01-01',
            'type_credit': 'AMORTISSABLE', 'capital_emprunte': '50000',
            'taux_interet': '1.5', 'duree_mois': '120', 'assurance_mensuelle': '10',
        })
        credit = CreditImmobilier.objects.get(nom_banque='Nouvelle banque')
        self.assertEqual(credit.echeances.count(), 120)


# =============================================================================
# Revue de novembre 2026 : chaque classe verrouille un constat (R-xx)
# =============================================================================

def _espionner_montants_pdf(appel):
    """Execute appel() et renvoie (resultat, montants imprimes dans le PDF)."""
    from core import pdf_generator
    montants = []
    original = pdf_generator.format_euro

    def espion(montant):
        montants.append(montant)
        return original(montant)

    with mock.patch.object(pdf_generator, 'format_euro', espion):
        resultat = appel()
    return resultat, montants


class ConnecteFixture(BaseFixture):
    """BaseFixture + un administrateur connecte."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_superuser('admin', 'a@b.c', 'motdepasse-solide-1')
        self.client.force_login(self.user)
        self.aujourd_hui = timezone.localdate()


class RevisionLoyerTests(ConnecteFixture):
    """R-01 : le courrier de revision n'indexe le loyer qu'une seule fois."""

    def setUp(self):
        super().setUp()
        self.debut_bail = self.aujourd_hui - timedelta(days=400)
        self.bail = Bail.objects.create(local=self.local, date_debut=self.debut_bail)
        BailTarification.objects.create(
            bail=self.bail, date_debut=self.debut_bail, loyer_hc=Decimal("1000"),
            charges=Decimal("80"), indice_reference=Decimal("100"), trimestre_reference="T1 2025",
        )
        Occupant.objects.create(bail=self.bail, nom="M", prenom="C", role='LOCATAIRE')

    def _demarrer_revision(self):
        """Etape 1 : formulaire de revision, +10 %, avec mise a jour du bail."""
        return self.client.post(f'/api/revision_loyer/{self.bail.pk}/', {
            'choix_indice': 'MANUEL', 'nouvel_indice_manuel': '110',
            'nouveau_trimestre_manuel': 'T1 2026',
            'date_application': self.aujourd_hui.isoformat(), 'update_bail': 'on',
        })

    def _valider(self, **modifs):
        donnees = {
            'date_fin_ancienne': (self.aujourd_hui - timedelta(days=1)).isoformat(),
            'date_debut': self.aujourd_hui.isoformat(),
            'loyer_hc': '1100.00', 'charges': '80.00', 'taxes': '0',
            'indice_reference': '110', 'trimestre_reference': 'T1 2026', 'reason': 'Revision',
        }
        donnees.update(modifs)
        return self.client.post(f'/api/creer_tarification_revision/{self.bail.pk}/', donnees)

    def test_calcul_apres_enregistrement_de_la_nouvelle_tarification(self):
        ancien = self.bail.tarifications.get()
        ancien.date_fin = self.aujourd_hui - timedelta(days=1)
        ancien.save()
        BailTarification.objects.create(
            bail=self.bail, date_debut=self.aujourd_hui, loyer_hc=Decimal("1100"),
            indice_reference=Decimal("110"),
        )
        self.bail.vider_cache_tarifications()

        revision = BailCalculator.calculer_revision_irl(
            self.bail, Decimal("110"), date_application=self.aujourd_hui
        )
        self.assertEqual(revision['ancien_loyer'], Decimal("1000"))
        self.assertEqual(revision['nouveau_loyer'], Decimal("1100.00"))

    def test_parcours_complet_de_l_assistant(self):
        reponse = self._demarrer_revision()
        self.assertEqual(reponse.status_code, 302)
        session = self.client.session['nouvelle_tarification']
        self.assertEqual(session['nouveau_loyer_hc'], "1100.00")
        self.assertEqual(session['charges'], "80.00")

        reponse, montants = _espionner_montants_pdf(self._valider)

        self.assertEqual(reponse.status_code, 200)
        self.assertEqual(reponse['Content-Type'], 'application/pdf')
        self.assertIn(Decimal("1100.00"), montants)
        self.assertNotIn(Decimal("1210.00"), montants)
        self.assertEqual(self.bail.tarifications.count(), 2)
        self.assertNotIn('nouvelle_tarification', self.client.session)

    def test_saisie_incoherente_affiche_un_message(self):
        """R-12 : une erreur de saisie reaffiche le formulaire, sans erreur 500."""
        self._demarrer_revision()
        avant_bail = self.debut_bail - timedelta(days=30)

        reponse = self._valider(
            date_fin_ancienne=(avant_bail - timedelta(days=1)).isoformat(),
            date_debut=avant_bail.isoformat(),
        )

        self.assertEqual(reponse.status_code, 400)
        self.assertContains(reponse, "Impossible d'enregistrer", status_code=400)
        # Rien n'a ete enregistre : l'ancienne tarification est restee ouverte.
        self.assertEqual(self.bail.tarifications.count(), 1)
        self.assertIsNone(self.bail.tarifications.get().date_fin)

    def test_montant_invalide_refuse(self):
        self._demarrer_revision()
        reponse = self._valider(loyer_hc='abc')
        self.assertContains(reponse, "Loyer HC", status_code=400)
        self.assertEqual(self.bail.tarifications.count(), 1)


class CreditModifieTests(ConnecteFixture):
    """R-02 : modifier un credit recalcule l'echeancier, sans perdre les paiements."""

    def setUp(self):
        super().setUp()
        self.credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2"), duree_mois=240, date_debut=date(2024, 1, 1),
        )
        CreditGenerator(self.credit).creer_echeances_en_base()
        self.credit.echeances.filter(numero_echeance__lte=3).update(
            payee=True, date_paiement=date(2024, 4, 1)
        )

    def _modifier(self, **modifs):
        donnees = {
            'immeuble': self.immeuble.pk, 'nom_banque': 'B', 'numero_pret': '',
            'capital_emprunte': '100000.00', 'taux_interet': '2.000', 'duree_mois': '240',
            'date_debut': '2024-01-01', 'type_credit': 'AMORTISSABLE',
            'assurance_mensuelle': '0.00',
        }
        donnees.update(modifs)
        return self.client.post(f'/app/credits/{self.credit.pk}/modifier/', donnees)

    def test_changement_de_taux(self):
        self._modifier(taux_interet='4')
        self.credit.refresh_from_db()

        premiere = self.credit.echeances.get(numero_echeance=1)
        self.assertEqual(self.credit.taux_interet, Decimal("4"))
        self.assertEqual(premiere.mensualite_totale, self.credit.mensualite)
        self.assertEqual(self.credit.echeances.filter(payee=True).count(), 3)

    def test_changement_de_nom_sans_recalcul(self):
        avant = list(self.credit.echeances.values_list('pk', flat=True))
        self._modifier(nom_banque='Nouveau nom')
        self.assertEqual(list(self.credit.echeances.values_list('pk', flat=True)), avant)


class CreditsEnCoursTests(BaseFixture):
    """R-03 : un pret solde ou pas encore demarre ne pese pas sur le cash-flow."""

    def setUp(self):
        super().setUp()
        bail = Bail.objects.create(local=self.local, date_debut=date(2020, 1, 1))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2020, 1, 1), loyer_hc=Decimal("1000"),
        )

    def _credit(self, debut, duree):
        return CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("50000"),
            taux_interet=Decimal("2"), duree_mois=duree, date_debut=debut,
        )

    def test_credit_solde(self):
        self._credit(date(2010, 1, 1), 60)
        self.assertEqual(RentabiliteCalculator.get_cashflow_mensuel(self.immeuble), Decimal("1000.00"))
        self.assertEqual(RatiosCalculator.get_taux_endettement(self.proprietaire), 0.0)

    def test_credit_futur(self):
        self._credit(timezone.localdate() + timedelta(days=60), 120)
        self.assertEqual(RentabiliteCalculator.get_cashflow_mensuel(self.immeuble), Decimal("1000.00"))

    def test_credit_en_cours_compte(self):
        credit = self._credit(timezone.localdate() - timedelta(days=60), 120)
        self.assertEqual(
            RentabiliteCalculator.get_cashflow_mensuel(self.immeuble),
            Decimal("1000.00") - credit.mensualite,
        )


class QuittanceProrataTests(BaseFixture):
    """R-04 : mois d'entree, de sortie, ou de revision factures au prorata."""

    def _bail(self, debut, fin=None, frequence='MENSUEL'):
        return Bail.objects.create(
            local=self.local, date_debut=debut, date_fin=fin, frequence_paiement=frequence,
        )

    def test_mois_d_entree(self):
        bail = self._bail(date(2024, 3, 15))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 3, 15), loyer_hc=Decimal("600"), charges=Decimal("50"),
        )
        montants = BailCalculator.calculer_montants_periode(bail, date(2024, 3, 1))

        # 17 jours sur 31
        self.assertEqual(montants['debut'], date(2024, 3, 15))
        self.assertEqual(montants['loyer_hc'], Decimal("329.03"))
        self.assertEqual(montants['charges'], Decimal("27.42"))
        self.assertEqual(montants['total'], Decimal("356.45"))
        self.assertTrue(montants['est_prorata'])

        complet = BailCalculator.calculer_montants_periode(bail, date(2024, 4, 1))
        self.assertEqual(complet['total'], Decimal("650.00"))
        self.assertFalse(complet['est_prorata'])

    def test_revision_en_cours_de_mois(self):
        bail = self._bail(date(2024, 1, 1))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 6, 14), loyer_hc=Decimal("600"),
        )
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 6, 15), loyer_hc=Decimal("660"),
        )
        montants = BailCalculator.calculer_montants_periode(bail, date(2024, 6, 1))
        # 600 x 14/30 + 660 x 16/30
        self.assertEqual(montants['loyer_hc'], Decimal("632.00"))

    def test_trimestre_d_entree(self):
        bail = self._bail(date(2024, 2, 15), frequence='TRIMESTRIEL')
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 2, 15), loyer_hc=Decimal("1800"),
        )
        montants = BailCalculator.calculer_montants_periode(bail, date(2024, 2, 1))
        # du 01/02 au 30/04/2024 : 90 jours, dont 76 de presence
        self.assertEqual(montants['fin'], date(2024, 4, 30))
        self.assertEqual(montants['loyer_hc'], Decimal("1520.00"))

    def test_trou_dans_les_tarifs_refuse(self):
        bail = self._bail(date(2024, 1, 1))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 5, 31), loyer_hc=Decimal("600"),
        )
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 6, 10), loyer_hc=Decimal("600"),
        )
        with self.assertRaises(TarificationNotFoundError):
            BailCalculator.calculer_montants_periode(bail, date(2024, 6, 1))

    def test_periode_apres_la_sortie(self):
        bail = self._bail(date(2024, 1, 1), fin=date(2024, 2, 29))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 1, 1), loyer_hc=Decimal("600"),
        )
        with self.assertRaises(InvalidPeriodError):
            BailCalculator.calculer_montants_periode(bail, date(2024, 3, 1))

        from core.views import generer_periodes_disponibles
        self.assertEqual(len(generer_periodes_disponibles(bail)), 2)

    def test_pdf_et_vue(self):
        bail = self._bail(date(2024, 3, 15))
        BailTarification.objects.create(
            bail=bail, date_debut=date(2024, 3, 15), loyer_hc=Decimal("600"),
        )
        from core.pdf_generator import PDFGenerator
        pdf, montants = _espionner_montants_pdf(
            lambda: PDFGenerator(bail).generer_quittance(['2024-03-01'])
        )
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertIn(Decimal("329.03"), montants)

        avis = PDFGenerator(bail).generer_avis_echeance(['2024-03-01'])
        self.assertTrue(avis.startswith(b'%PDF'))

        User.objects.create_superuser('admin', 'a@b.c', 'motdepasse-solide-1')
        self.client.login(username='admin', password='motdepasse-solide-1')
        reponse = self.client.post(f'/api/quittance/{bail.pk}/', {'periodes': ['2024-03-01']})
        self.assertEqual(reponse['Content-Type'], 'application/pdf')
        reponse = self.client.post(f'/api/quittance/{bail.pk}/', {'periodes': ['2024-02-01']})
        self.assertEqual(reponse.status_code, 400)
        reponse = self.client.post(f'/api/quittance/{bail.pk}/', {'periodes': ['pas-une-date']})
        self.assertEqual(reponse.status_code, 400)


class BailEnCoursTests(ConnecteFixture):
    """R-08 : une seule definition du « bail en cours » pour l'affichage et les calculs."""

    def _bail(self, debut, fin=None, actif=True):
        bail = Bail.objects.create(local=self.local, date_debut=debut, date_fin=fin, actif=actif)
        BailTarification.objects.create(bail=bail, date_debut=debut, loyer_hc=Decimal("500"))
        return bail

    def test_bail_termine_reste_coche_actif(self):
        bail = self._bail(date(2023, 1, 1), fin=date(2024, 6, 30))
        self.assertIsNone(self.local.bail_en_cours())
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/locaux/').content.decode()
        self.assertIn('Vacant', html)
        self.assertIn('Dernier bail', html)  # toujours accessible (solde de tout compte)
        self.assertIn(f'/app/baux/{bail.pk}/', html)
        self.assertEqual(RentabiliteCalculator.get_cashflow_mensuel(self.immeuble), Decimal("0.00"))

    def test_bail_avec_date_de_sortie_future_compte(self):
        self._bail(date(2023, 1, 1), fin=self.aujourd_hui + timedelta(days=90))
        self.assertIsNotNone(self.local.bail_en_cours())
        self.assertEqual(RentabiliteCalculator.get_cashflow_mensuel(self.immeuble), Decimal("500.00"))

    def test_bail_a_venir(self):
        self._bail(self.aujourd_hui + timedelta(days=30))
        self.assertIsNone(self.local.bail_en_cours())
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/locaux/').content.decode()
        self.assertIn('Bail a venir', html)


class AdressesInvalidesTests(ConnecteFixture):
    """R-09 / R-10 : pas d'erreur 500 sur une adresse modifiee ; dates de l'onglet Documents."""

    def test_onglet_inconnu(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        self.assertEqual(self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/xyz/').status_code, 404)
        self.assertEqual(self.client.get(f'/app/baux/{bail.pk}/tab/xyz/').status_code, 404)
        # ?tab= inconnu sur la page complete : retour a l'onglet par defaut
        self.assertEqual(self.client.get(f'/app/immeubles/{self.immeuble.pk}/?tab=xyz').status_code, 200)

    def test_annee_illisible(self):
        url = f'/app/immeubles/{self.immeuble.pk}/fiscal/?annee=abc'
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_onglet_documents_affiche_les_dates(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1), date_fin=date(2024, 3, 31))
        html = self.client.get(f'/app/baux/{bail.pk}/tab/documents/').content.decode()
        self.assertIn('de <strong>Janvier 2024</strong>', html)
        self.assertIn('a <strong>Mars 2024</strong>', html)


class IntegriteFormulairesTests(ConnecteFixture):
    """R-11 : le parent d'un objet vient de l'adresse, pas d'un champ cache modifiable."""

    def setUp(self):
        super().setUp()
        self.autre_immeuble = Immeuble.objects.create(
            nom="Autre", adresse="b", ville="Lyon", code_postal="69002",
        )
        self.autre_local = Local.objects.create(
            immeuble=self.autre_immeuble, numero_porte="9", surface_m2=Decimal("20")
        )

    def test_bail_non_deplacable(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        self.client.post(f'/app/baux/{bail.pk}/modifier/', {
            'local': self.autre_local.pk, 'date_debut': '2024-01-01', 'type_charges': 'PROVISION',
            'frequence_paiement': 'MENSUEL', 'depot_garantie': '0', 'actif': 'on', 'taux_tva': '20',
        })
        bail.refresh_from_db()
        self.assertEqual(bail.local, self.local)

    def test_local_cree_dans_l_immeuble_de_l_adresse(self):
        self.client.post(f'/app/immeubles/{self.immeuble.pk}/locaux/creer/', {
            'immeuble': self.autre_immeuble.pk, 'numero_porte': '2', 'type_local': 'APPART',
            'etage': '0', 'surface_m2': '30',
        })
        self.assertEqual(Local.objects.get(numero_porte='2').immeuble, self.immeuble)

    def test_cle_d_un_autre_immeuble_refusee(self):
        cle_autre = CleRepartition.objects.create(immeuble=self.autre_immeuble, nom="Autre cle")
        reponse = self.client.post('/app/depenses/ajouter/', {
            'immeuble': self.immeuble.pk, 'libelle': 'EDF', 'montant': '100',
            'date': '2024-05-01', 'cle_repartition': cle_autre.pk,
        })
        self.assertEqual(reponse.status_code, 200)  # formulaire reaffiche avec l'erreur
        self.assertFalse(Depense.objects.filter(libelle='EDF').exists())

        qp = QuotePart(cle=cle_autre, local=self.local, valeur=Decimal("10"))
        with self.assertRaises(ValidationError):
            qp.full_clean()


class DeconnexionTests(ConnecteFixture):
    """R-17 : un simple lien ne doit pas suffire a deconnecter."""

    def test_get_ne_deconnecte_pas(self):
        self.client.get('/app/logout/')
        self.assertEqual(self.client.get('/app/').status_code, 200)

    def test_post_deconnecte(self):
        self.client.post('/app/logout/')
        self.assertEqual(self.client.get('/app/').status_code, 302)


class SauvegardeTests(TestCase):
    """R-06 : la sauvegarde contient la base ET les justificatifs."""

    def test_archive_complete(self):
        from core.management.commands.sauvegarder import Command

        with tempfile.TemporaryDirectory() as dossier:
            dossier = Path(dossier)
            base = dossier / 'db.sqlite3'
            import sqlite3
            connexion = sqlite3.connect(base)
            connexion.execute('CREATE TABLE t (x INTEGER)')
            connexion.commit()
            connexion.close()
            media = dossier / 'media' / 'justificatifs_fiscaux'
            media.mkdir(parents=True)
            (media / 'taxe.pdf').write_bytes(b'%PDF-test')
            archive = dossier / 'sauvegarde.tar.gz'

            with override_settings(MEDIA_ROOT=dossier / 'media'), \
                    mock.patch.object(Command, 'chemin_base', return_value=base):
                call_command('sauvegarder', str(archive), stdout=mock.MagicMock())

            with tarfile.open(archive) as contenu:
                noms = contenu.getnames()
        self.assertIn('db.sqlite3', noms)
        self.assertIn('media/justificatifs_fiscaux/taxe.pdf', noms)


class IndicateursImmeubleTests(BaseFixture):
    """Etape 1 : indicateurs de l'ancien tableau de bord repris dans /app/."""

    def test_indicateurs(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2020, 1, 1))
        BailTarification.objects.create(bail=bail, date_debut=date(2020, 1, 1), loyer_hc=Decimal("1000"))
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("0"), duree_mois=200, date_debut=timezone.localdate() - timedelta(days=30),
        )
        ind = RatiosCalculator.get_indicateurs_immeuble(self.immeuble)

        self.assertEqual(ind['surface_totale'], Decimal("50"))
        self.assertAlmostEqual(ind['loyer_m2_mensuel'], 20.0)          # 1000 / 50
        self.assertAlmostEqual(ind['prix_m2_achat'], 4400.0)           # 220 000 / 50
        self.assertAlmostEqual(ind['ratio_endettement'], 50.0)         # 500 / 1000
        self.assertAlmostEqual(ind['multiplicateur'], 200000 / 12000)  # valeur / loyers annuels
        self.assertEqual(credit.mensualite, Decimal("500.00"))

    def test_sans_loyer_ni_surface(self):
        self.local.surface_m2 = Decimal("0")
        self.local.save()
        ind = RatiosCalculator.get_indicateurs_immeuble(self.immeuble)
        self.assertIsNone(ind['ratio_endettement'])
        self.assertIsNone(ind['prix_m2_achat'])

    def test_onglet_general(self):
        User.objects.create_superuser('admin', 'a@b.c', 'motdepasse-solide-1')
        self.client.login(username='admin', password='motdepasse-solide-1')
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/general/').content.decode()
        self.assertIn("Ratio d'endettement", html)
        self.assertIn("Prix d'achat (hors frais)", html)


# =============================================================================
# Etape 2 : ecrans repris de l'ancienne interface d'administration
# =============================================================================

class ProprietairesTests(ConnecteFixture):

    def test_liste_creation_suppression(self):
        self.assertContains(self.client.get('/app/proprietaires/'), 'Dupont')
        self.client.post('/app/proprietaires/creer/', {
            'nom': 'SCI Nouvelle', 'type_proprietaire': 'SOCIETE',
            'adresse': '2 rue B', 'code_postal': '69002', 'ville': 'Lyon',
        })
        self.assertTrue(Proprietaire.objects.filter(nom='SCI Nouvelle').exists())

        self.client.post(f'/app/proprietaires/{self.proprietaire.pk}/supprimer/')
        self.immeuble.refresh_from_db()
        self.assertIsNone(self.immeuble.proprietaire)  # l'immeuble est conserve


class ChargesFiscalesTests(ConnecteFixture):

    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.reglages = override_settings(MEDIA_ROOT=self.media)
        self.reglages.enable()

    def tearDown(self):
        self.reglages.disable()
        import shutil
        shutil.rmtree(self.media, ignore_errors=True)
        super().tearDown()

    def _envoyer(self, nom_fichier, contenu=b'%PDF-1.4 test'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(f'/app/immeubles/{self.immeuble.pk}/charges-fiscales/creer/', {
            'date_facture': '2024-10-15', 'type_charge': 'TAXE_FONCIERE', 'montant': '850',
            'libelle': 'Taxe fonciere 2024',
            'justificatif': SimpleUploadedFile(nom_fichier, contenu),
        })

    def test_creation_avec_justificatif(self):
        reponse = self._envoyer('taxe.pdf')
        self.assertEqual(reponse.status_code, 204)
        charge = ChargeFiscale.objects.get()
        self.assertEqual(charge.immeuble, self.immeuble)
        self.assertEqual((charge.date_facture, charge.annee), (date(2024, 10, 15), 2024))  # année déduite
        self.assertTrue(Path(charge.justificatif.path).exists())

        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2024)
        self.assertEqual(bilan['charges']['total_charges_deductibles'], Decimal("850"))
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/fiscal/?annee=2024').content.decode()
        self.assertIn('justificatif', html)

        chemin = Path(charge.justificatif.path)
        self.client.post(f'/app/charges-fiscales/{charge.pk}/supprimer/')
        self.assertFalse(ChargeFiscale.objects.exists())
        self.assertFalse(chemin.exists())  # le fichier est efface du disque

    def test_format_refuse(self):
        reponse = self._envoyer('page.html', b'<script>alert(1)</script>')
        self.assertEqual(reponse.status_code, 200)  # formulaire reaffiche
        self.assertContains(reponse, 'Format refuse')
        self.assertFalse(ChargeFiscale.objects.exists())


class OngletChargesTests(ConnecteFixture):
    """Onglet Charges de l'immeuble : liste des dépenses d'une année et part de chaque local."""

    def setUp(self):
        super().setUp()
        self.local2 = Local.objects.create(immeuble=self.immeuble, numero_porte="2", surface_m2=Decimal("30"))
        self.cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Charges generales")
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("600"))
        QuotePart.objects.create(cle=self.cle, local=self.local2, valeur=Decimal("400"))
        eau = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                            prix_unitaire=Decimal("4.5"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 3, 10),
                               libelle="Menage parties communes", montant=Decimal("1000"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=eau, date=date(2025, 6, 1),
                               libelle="Facture eau", montant=Decimal("300"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=None, date=date(2025, 7, 1),
                               libelle="Serrurier", montant=Decimal("120"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2024, 12, 31),
                               libelle="Ancienne facture", montant=Decimal("999"))
        Consommation.objects.create(local=self.local2, cle_repartition=eau, date_releve=date(2025, 12, 1),
                                    index_debut=Decimal("100"), index_fin=Decimal("120"))

    def test_calcul_de_l_annee(self):
        from core.charges import annees_disponibles, charges_de_l_annee

        resultat = charges_de_l_annee(self.immeuble, 2025)
        self.assertEqual(len(resultat['lignes']), 3)  # la facture de 2024 n'y est pas
        self.assertEqual(resultat['total'], Decimal("1420"))
        self.assertEqual(resultat['total_reparti'], Decimal("1000"))
        self.assertEqual(resultat['total_non_reparti'], Decimal("420"))  # eau (au compteur) + sans clé
        parts = {l['local'].numero_porte: l for l in resultat['par_local']}
        self.assertEqual(parts["1"]['total'], Decimal("600.00"))
        self.assertEqual(parts["2"]['depenses'], Decimal("400.00"))
        self.assertEqual(parts["2"]['consommations'], Decimal("90.00"))  # 20 m3 x 4,50
        self.assertEqual(parts["2"]['total'], Decimal("490.00"))

        resultat = charges_de_l_annee(self.immeuble, 2025, self.local2)
        self.assertEqual([l['part_local'] for l in resultat['lignes']], [None, None, Decimal("400.00")])
        self.assertEqual(resultat['part_local']['total'], Decimal("490.00"))
        self.assertEqual(annees_disponibles(self.immeuble, date(2026, 5, 1)), [2026, 2025, 2024])

    def test_onglet_avec_filtres(self):
        url = f'/app/immeubles/{self.immeuble.pk}/tab/charges/'
        html = self.client.get(url + '?annee=2025').content.decode()
        self.assertIn('Menage parties communes', html)
        self.assertNotIn('Ancienne facture', html)
        self.assertIn('Charges generales', html)  # les clés de répartition sont dans cet onglet
        self.assertIn('data-adresse="?tab=charges&amp;annee=2025"', html)

        html = self.client.get(url + f'?annee=2025&local={self.local2.pk}').content.decode()
        self.assertIn('Part de la porte 2', html)
        self.assertIn('490,00', html)

        # Filtres invalides : année en cours, tout l'immeuble (pas d'erreur)
        reponse = self.client.get(url + '?annee=abc&local=99999')
        self.assertEqual(reponse.status_code, 200)
        self.assertNotIn('Part de la porte', reponse.content.decode())

        # La page de l'immeuble transmet les filtres de l'adresse à l'onglet
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/?tab=charges&annee=2025&local={self.local2.pk}'
                               ).content.decode()
        self.assertIn(f'tab/charges/?annee=2025&amp;local={self.local2.pk}', html)

        # Lien depuis la fiche du bail
        bail = Bail.objects.create(local=self.local2, date_debut=date(2025, 1, 1))
        html = self.client.get(f'/app/baux/{bail.pk}/').content.decode()
        self.assertIn(f'?tab=charges&amp;local={self.local2.pk}', html)


class DocumentsGeneresTests(ConnecteFixture):
    """Copies des documents fabriqués : liste du bail, regénération, suppression."""

    def setUp(self):
        super().setUp()
        self.bail = Bail.objects.create(local=self.local, date_debut=date(2025, 1, 1))
        self.tarif = BailTarification.objects.create(bail=self.bail, date_debut=date(2025, 1, 1),
                                                     loyer_hc=Decimal("600"), charges=Decimal("50"))
        Occupant.objects.create(bail=self.bail, nom="Martin", prenom="Claire", role='LOCATAIRE')

    def quittance(self, *periodes):
        reponse = self.client.post(f'/api/quittance/{self.bail.pk}/', {'periodes': list(periodes)})
        self.assertEqual(reponse.status_code, 200, reponse.content[:200])
        return reponse

    def test_copie_gardee_et_remplacee(self):
        self.quittance('2025-03-01')
        copie = DocumentGenere.objects.get()
        self.assertEqual((copie.source, copie.libelle), ("APPLICATION", "Quittance du 01/03/2025 au 31/03/2025"))
        self.assertEqual(copie.montant_resume, ('Total', Decimal("650.00")))
        premier_fichier = copie.fichier.path
        self.assertTrue(Path(premier_fichier).exists())

        # Le même document refait remplace la copie (pas de doublon, ancien fichier effacé)
        self.quittance('2025-03-01')
        self.assertEqual(DocumentGenere.objects.count(), 1)
        copie = DocumentGenere.objects.get()
        if copie.fichier.path != premier_fichier:
            self.assertFalse(Path(premier_fichier).exists())
        self.quittance('2025-04-01')
        self.assertEqual(DocumentGenere.objects.count(), 2)

        # Liste dans l'onglet Documents, et ouverture du PDF
        html = self.client.get(f'/app/baux/{self.bail.pk}/tab/documents/').content.decode()
        self.assertIn('Quittance du 01/03/2025 au 31/03/2025', html)
        reponse = self.client.get(f'/app/documents-generes/{copie.pk}/')
        self.assertEqual(reponse['Content-Type'], 'application/pdf')
        self.assertTrue(b''.join(reponse.streaming_content).startswith(b'%PDF'))

    def test_regenerer_apres_un_changement(self):
        self.quittance('2025-03-01')
        copie = DocumentGenere.objects.get()
        url = f'/app/documents-generes/{copie.pk}/regenerer/'
        self.assertEqual(self.client.get(url).status_code, 405)  # seulement par le bouton (POST)

        html = self.client.post(url).content.decode()
        self.assertIn('montants identiques', html)

        self.tarif.charges = Decimal("80")
        self.tarif.save()
        html = self.client.post(url).content.decode()
        self.assertIn('les montants ont changé', html)
        self.assertEqual(DocumentGenere.objects.get().montant_resume, ('Total', Decimal("680.00")))

    def test_regularisation_enregistree_regeneree_puis_copie_supprimee(self):
        cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        QuotePart.objects.create(cle=cle, local=self.local, valeur=Decimal("100"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=cle, date=date(2025, 6, 1),
                               libelle="Menage", montant=Decimal("500"))
        self.client.post(f'/api/regularisation/{self.bail.pk}/',
                         {'date_debut': '2025-01-01', 'date_fin': '2025-12-31', 'enregistrer_historique': 'on'})
        copie = DocumentGenere.objects.get()
        self.assertTrue(copie.params['enregistrer_regularisation'])
        self.assertEqual(Regularisation.objects.get().montant_reel, Decimal("500.00"))

        # Une dépense oubliée : regénérer met aussi l'historique à jour
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=cle, date=date(2025, 9, 1),
                               libelle="Assurance", montant=Decimal("300"))
        html = self.client.post(f'/app/documents-generes/{copie.pk}/regenerer/').content.decode()
        self.assertIn("historique des régularisations", html)
        self.assertEqual(Regularisation.objects.get().montant_reel, Decimal("800.00"))

        # Supprimer la copie : le fichier part, la régularisation enregistrée reste
        fichier = Path(DocumentGenere.objects.get().fichier.path)
        self.assertIn("Seule la copie", self.client.get(f'/app/documents-generes/{copie.pk}/supprimer/').content.decode())
        reponse = self.client.post(f'/app/documents-generes/{copie.pk}/supprimer/')
        self.assertEqual(reponse['HX-Redirect'], f'/app/baux/{self.bail.pk}/?tab=documents')
        self.assertFalse(DocumentGenere.objects.exists())
        self.assertFalse(fichier.exists())
        self.assertEqual(Regularisation.objects.count(), 1)

    def test_erreur_de_regeneration_et_suppression_du_bail(self):
        self.quittance('2025-03-01')
        copie = DocumentGenere.objects.get()
        fichier = Path(copie.fichier.path)
        self.tarif.delete()  # plus de tarification : impossible de refaire la quittance
        html = self.client.post(f'/app/documents-generes/{copie.pk}/regenerer/').content.decode()
        self.assertIn('Impossible de regénérer', html)
        self.assertTrue(fichier.exists())  # l'ancienne copie est gardée

        self.bail.delete()  # suppression en cascade : le fichier part aussi
        self.assertFalse(fichier.exists())

    def test_solde_et_revision_gardes(self):
        self.client.post(f'/api/solde_tout_compte/{self.bail.pk}/',
                         {'date_sortie': '2025-06-30', 'statut_loyer': 'PAYE_TOTAL', 'montant_retenues': '50',
                          'desc_retenues': 'Menage'})
        self.tarif.indice_reference = Decimal("140")
        self.tarif.save()
        self.client.post(f'/api/revision_loyer/{self.bail.pk}/',
                         {'choix_indice': 'MANUEL', 'nouvel_indice_manuel': '145', 'nouveau_trimestre_manuel': 'T1 2026',
                          'date_application': '2026-01-01'})
        libelles = set(DocumentGenere.objects.values_list('libelle', flat=True))
        self.assertEqual(libelles, {"Solde de tout compte au 30/06/2025", "Révision du loyer au 01/01/2026"})
        copie = DocumentGenere.objects.get(type_document='solde_tout_compte')
        html = self.client.post(f'/app/documents-generes/{copie.pk}/regenerer/').content.decode()
        self.assertIn('montants identiques', html)


class EauTests(ConnecteFixture):
    """Eau au compteur réel : prix tiré des factures, relevés irréguliers, reste au local sans compteur."""

    def setUp(self):
        super().setUp()
        # self.local = appartement A ; B = appartement ; P = commerce sans compteur (paie le reste)
        self.b = Local.objects.create(immeuble=self.immeuble, numero_porte="B", surface_m2=Decimal("40"))
        self.p = Local.objects.create(immeuble=self.immeuble, numero_porte="P", surface_m2=Decimal("80"),
                                      type_local='COMMERCE')
        self.eau = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                                 prix_unitaire=Decimal("3"), local_du_reste=self.p)
        # Factures décalées par rapport à l'année : 1 m³/j à 4 €, puis 2 m³/j à 5 €, puis 1 m³/j à 5 €
        for debut, fin, m3, montant in [(date(2024, 10, 1), date(2025, 3, 31), 182, 728),
                                        (date(2025, 4, 1), date(2025, 9, 30), 366, 1830),
                                        (date(2025, 10, 1), date(2026, 3, 31), 182, 910)]:
            Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.eau, date=fin, libelle="Eau",
                                   montant=Decimal(montant), date_debut=debut, date_fin=fin, volume_m3=Decimal(m3))
        # A : relevés irréguliers, 0,25 m³/j ; le 2e relevé sans date de début (suite du premier)
        Consommation.objects.create(local=self.local, cle_repartition=self.eau, date_debut=date(2024, 12, 31),
                                    date_releve=date(2025, 6, 30), index_debut=Decimal("100"),
                                    index_fin=Decimal("145.25"))
        Consommation.objects.create(local=self.local, cle_repartition=self.eau, date_releve=date(2025, 12, 31),
                                    index_debut=Decimal("145.25"), index_fin=Decimal("191.25"))
        # B : un seul relevé jusqu'au 30/09 (0,2 m³/j) ; ensuite estimé
        Consommation.objects.create(local=self.b, cle_repartition=self.eau, date_debut=date(2025, 1, 1),
                                    date_releve=date(2025, 9, 30), index_debut=Decimal("0"),
                                    index_fin=Decimal("54.4"))

    def calcul(self):
        from core.eau import CalculEau
        return CalculEau(self.eau, date(2025, 1, 1), date(2025, 12, 31))

    def test_prix_reel_reste_et_alertes(self):
        calcul = self.calcul()
        # 2025 : 90 j x 1 m³ (4 €) + 183 j x 2 m³ (5 €) + 92 j x 1 m³ (5 €)
        self.assertEqual(round(calcul.volume_general, 6), Decimal("548"))
        self.assertEqual(round(calcul.cout_total, 6), Decimal("2650"))
        self.assertEqual(calcul.prix_affiche(), Decimal("4.8358"))
        self.assertEqual(round(calcul.m3_local(self.local), 6), Decimal("91.25"))
        # B : 272 j relevés + 92 j estimés après le 30/09 + le 1er janvier (avant son relevé)
        self.assertEqual(round(calcul.m3_local(self.b), 6), Decimal("73.0"))
        self.assertEqual(round(calcul.m3_reste(), 6), Decimal("383.75"))
        lignes = {(l['local'].numero_porte, l['reste']): l for l in calcul.repartition()}
        self.assertEqual(lignes[("B", False)]['jours_estimes'], 93)
        # Tout le coût de l'année est réparti, à l'arrondi près
        total = sum(l['montant'] for l in lignes.values())
        self.assertLessEqual(abs(total - Decimal("2650")), Decimal("0.03"))
        self.assertTrue(any("Porte B : dernier relevé le 30/09/2025" in a for a in calcul.alertes))
        # Reste par jour 1,55 m³ d'avril à septembre contre 0,55 sinon : signalé (fuite ou été)
        self.assertTrue(any("inhabituel du 01/04/2025 au 30/09/2025" in a for a in calcul.alertes))

    def test_facture_manquante(self):
        Depense.objects.filter(date_debut=date(2025, 10, 1)).delete()
        calcul = self.calcul()
        self.assertTrue(any("Pas de facture d'eau du 01/10/2025 au 31/12/2025" in a for a in calcul.alertes))
        # Le reste n'est compté que sur les jours couverts par une facture (01/01 - 30/09)
        self.assertEqual(round(calcul.m3_reste(), 6), Decimal("333.15"))

    def test_facture_sans_m3_signalee(self):
        from core.charges import charges_de_l_annee
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.eau, date=date(2025, 6, 1),
                               libelle="Eau sans m3", montant=Decimal("300"))
        self.assertTrue(any("sans m³" in a for a in self.calcul().alertes))
        self.assertEqual(charges_de_l_annee(self.immeuble, 2025)['total_non_reparti'], Decimal("300"))

    def test_sous_compteurs_plus_hauts_que_le_compteur_general(self):
        Consommation.objects.create(local=self.b, cle_repartition=self.eau, date_releve=date(2025, 12, 31),
                                    index_debut=Decimal("54.4"), index_fin=Decimal("2000"))
        calcul = self.calcul()
        self.assertEqual(calcul.m3_reste(), 0)
        self.assertTrue(any("dépassent le compteur général" in a for a in calcul.alertes))

    def test_regularisation_appartement_et_commerce(self):
        from core.pdf_generator import PDFGenerator
        bail_a = Bail.objects.create(local=self.local, date_debut=date(2025, 7, 1))
        BailTarification.objects.create(bail=bail_a, date_debut=date(2025, 7, 1), loyer_hc=Decimal("500"),
                                        charges=Decimal("0"))
        bail_p = Bail.objects.create(local=self.p, date_debut=date(2020, 1, 1), frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(bail=bail_p, date_debut=date(2020, 1, 1), loyer_hc=Decimal("3000"),
                                        charges=Decimal("0"))
        prix = self.calcul().prix
        generateur = PDFGenerator(bail_a)
        generateur.generer_regularisation('2025-01-01', '2025-12-31', False)
        # A présent du 01/07 au 31/12 : 184 j x 0,25 = 46 m³ au prix réel de l'année
        self.assertEqual(generateur.resultat_regularisation['total_reel'],
                         (Decimal("46") * prix).quantize(Decimal("0.01")))
        generateur = PDFGenerator(bail_p)
        generateur.generer_regularisation('2025-01-01', '2025-12-31', False)
        self.assertEqual(generateur.resultat_regularisation['total_reel'],
                         (Decimal("383.75") * prix).quantize(Decimal("0.01")))

    def test_onglets_formulaires_et_validation(self):
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/consommations/?annee=2025').content.decode()
        self.assertIn('Prix réel du m³', html)
        self.assertIn('4,8358', html)
        self.assertIn('payé par la porte P', html)
        # Onglet Charges : les factures d'eau sont réparties aux compteurs, pas « non réparties »
        from core.charges import charges_de_l_annee
        resultat = charges_de_l_annee(self.immeuble, 2025)
        self.assertEqual(resultat['total_non_reparti'], 0)
        parts = {l['local'].numero_porte: l['consommations'] for l in resultat['par_local']}
        self.assertLessEqual(abs(sum(parts.values()) - Decimal("2650")), Decimal("0.03"))
        # Relevé pré-rempli à partir du précédent
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/consommations/creer/'
                               f'?local={self.b.pk}&cle={self.eau.pk}').content.decode()
        self.assertIn('value="2025-09-30"', html)
        self.assertIn('value="54.40"', html)
        # Facture d'eau : période obligatoire ; clé au mode consommation
        depense = Depense(immeuble=self.immeuble, cle_repartition=self.eau, date=date(2026, 1, 1), libelle="x",
                          montant=Decimal("10"), volume_m3=Decimal("2"))
        with self.assertRaises(ValidationError):
            depense.full_clean()
        generales = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        depense.cle_repartition, depense.date_debut, depense.date_fin = generales, date(2025, 1, 1), date(2025, 2, 1)
        with self.assertRaises(ValidationError):
            depense.full_clean()
        generales.local_du_reste = self.p
        with self.assertRaises(ValidationError):
            generales.full_clean()


class ChargesNonRecuperablesTests(ConnecteFixture):
    """Factures payées par le propriétaire : saisie rapide, onglet Charges, point comptable."""

    def setUp(self):
        super().setUp()
        self.cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("100"))

    def saisir(self, **valeurs):
        donnees = {'immeuble': self.immeuble.pk, 'libelle': 'Facture', 'montant': '1200', 'date': '2025-10-15'}
        donnees.update(valeurs)
        return self.client.post('/app/depenses/ajouter/', donnees)

    def test_saisie_rapide_selon_la_nature(self):
        # À répartir : la clé est obligatoire
        self.assertEqual(self.saisir(nature='REPARTIR').status_code, 200)
        self.assertFalse(Depense.objects.exists())
        self.assertEqual(self.saisir(nature='REPARTIR', cle_repartition=self.cle.pk).status_code, 302)
        self.assertEqual(Depense.objects.get().montant, Decimal("1200"))
        Depense.objects.all().delete()

        # Non récupérable : pas de dépense, une charge datée, année fiscale déduite
        self.assertEqual(self.saisir(nature='NON_RECUPERABLE').status_code, 200)  # type manquant
        self.assertEqual(self.saisir(nature='NON_RECUPERABLE', type_charge='FRAIS_COMPTABLE',
                                     libelle='Honoraires comptables').status_code, 302)
        charge = ChargeFiscale.objects.get()
        self.assertEqual((charge.date_facture, charge.annee, charge.montant), (date(2025, 10, 15), 2025, Decimal("1200")))
        self.assertFalse(Depense.objects.exists())
        ChargeFiscale.objects.all().delete()

        # Les deux : taxe foncière dont 150 € d'ordures ménagères à répartir, même justificatif
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.assertEqual(self.saisir(nature='MIXTE', type_charge='TAXE_FONCIERE', cle_repartition=self.cle.pk,
                                     montant_a_repartir='1200').status_code, 200)  # part >= total : refusée
        reponse = self.saisir(nature='MIXTE', type_charge='TAXE_FONCIERE', cle_repartition=self.cle.pk,
                              montant_a_repartir='150', libelle='Taxe fonciere 2025',
                              justificatif=SimpleUploadedFile('taxe.pdf', b'%PDF-1.4 taxe'))
        self.assertEqual(reponse.status_code, 302)
        depense, charge = Depense.objects.get(), ChargeFiscale.objects.get()
        self.assertEqual((depense.montant, charge.montant), (Decimal("150"), Decimal("1050")))
        self.assertEqual(depense.justificatif.name, charge.justificatif.name)
        self.assertTrue(Path(depense.justificatif.path).exists())

    def test_onglet_charges_et_point_comptable(self):
        from core import comptable
        ChargeFiscale.objects.create(immeuble=self.immeuble, type_charge='ASSURANCE_PNO', annee=2025,
                                     date_facture=date(2025, 2, 15), montant=Decimal("439.50"), libelle="PNO 2025")
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/charges/?annee=2025').content.decode()
        self.assertIn('Non récupérables 2025', html)
        self.assertIn('PNO 2025', html)
        self.assertIn('439,50', html)
        # Saisie aujourd'hui, mais facture de février 2025 : point comptable du 1er trimestre 2025
        ids = lambda annee, t: [l.get('charge_fiscale_id') for l in comptable.contenu(annee, t)['depenses_et_charges_sans_piece']]
        self.assertEqual(len([i for i in ids(2025, 1) if i]), 1)
        aujourd_hui = timezone.localdate()
        self.assertEqual([i for i in ids(aujourd_hui.year, (aujourd_hui.month - 1) // 3 + 1) if i], [])

    def test_reprise_des_charges_existantes(self):
        import importlib
        from django.apps import apps
        migration = importlib.import_module('core.migrations.0026_charges_non_recuperables')
        sans_piece = ChargeFiscale.objects.create(immeuble=self.immeuble, type_charge='TRAVAUX', annee=2024,
                                                  montant=Decimal("100"))
        avec_piece = ChargeFiscale.objects.create(immeuble=self.immeuble, type_charge='TRAVAUX', annee=2024,
                                                  montant=Decimal("200"))
        PieceRecue.objects.create(fichier='justificatifs/2024/x.jpg', nom_origine='x.jpg', empreinte='x' * 64,
                                  statut='TRAITEE', charge_fiscale=avec_piece, date_document=date(2024, 3, 1))
        migration.dater_les_charges_existantes(apps, None)
        sans_piece.refresh_from_db()
        avec_piece.refresh_from_db()
        self.assertEqual(sans_piece.date_facture, timezone.localdate())
        self.assertEqual(avec_piece.date_facture, date(2024, 3, 1))


class CoproprieteTests(ConnecteFixture):
    """Bien en copropriété (un seul local) : relevés du syndic découpés en part locative, fonds de
    travaux et part non récupérable ; solde d'exercice ; aide 2044. Montants calculés À LA MAIN.

    Exercice 2025 : 4 appels trimestriels de 259,88 € dont 143,06 € de locatif et 11,86 € de fonds
    de travaux ; solde reçu le 20/03/2026 : 35,40 € en faveur du propriétaire, total locatif réel
    de l'exercice 540,00 €.
    """

    def setUp(self):
        super().setUp()
        self.bail = Bail.objects.create(local=self.local, date_debut=date(2025, 1, 1))
        BailTarification.objects.create(bail=self.bail, date_debut=date(2025, 1, 1), loyer_hc=Decimal("500"),
                                        charges=Decimal("40"))
        self.appels = [self.appel(date(2025, mois, 5), date(2025, mois, 1), fin)
                       for mois, fin in ((1, date(2025, 3, 31)), (4, date(2025, 6, 30)),
                                         (7, date(2025, 9, 30)), (10, date(2025, 12, 31)))]

    def appel(self, le, debut, fin, montant="259.88", locatif="143.06", fonds="11.86"):
        return ReleveCopropriete.objects.create(
            immeuble=self.immeuble, nature='PROVISION', date=le, date_debut=debut, date_fin=fin,
            montant=Decimal(montant), part_locative=Decimal(locatif), fonds_travaux=Decimal(fonds))

    def solde(self, locatif_reel="540.00", montant="-35.40"):
        return ReleveCopropriete.objects.create(
            immeuble=self.immeuble, nature='SOLDE', date=date(2026, 3, 20), date_debut=date(2025, 1, 1),
            date_fin=date(2025, 12, 31), montant=Decimal(montant),
            locatif_reel_exercice=Decimal(locatif_reel) if locatif_reel is not None else None)

    def regulariser(self, debut='2025-01-01', fin='2025-12-31'):
        from core.pdf_generator import PDFGenerator
        g = PDFGenerator(self.bail)
        g.generer_regularisation(debut, fin, False)
        return g.resultat_regularisation

    def test_decoupage_d_un_appel(self):
        releve = self.appels[0]
        releve.refresh_from_db()
        # 259,88 = 143,06 (locatif) + 11,86 (fonds de travaux) + 104,96 (non récupérable)
        self.assertEqual(releve.depense.montant, Decimal("143.06"))
        self.assertEqual((releve.depense.date_debut, releve.depense.date_fin), (date(2025, 1, 1), date(2025, 3, 31)))
        self.assertEqual(releve.charge.montant, Decimal("104.96"))
        self.assertEqual((releve.charge.type_charge, releve.charge.annee), ('FRAIS_COPROPRIETE', 2025))
        self.assertEqual(releve.charge_fonds.montant, Decimal("11.86"))
        self.assertEqual(releve.charge_fonds.type_charge, 'FONDS_TRAVAUX')
        # Un seul local : clé « Charges de copropriété » créée, 100 % pour lui
        self.assertEqual(releve.depense.cle_repartition.nom, "Charges de copropriété")
        self.assertEqual(list(releve.depense.cle_repartition.quote_parts.values_list('local_id', flat=True)),
                         [self.local.pk])
        self.assertEqual(CleRepartition.objects.filter(immeuble=self.immeuble).count(), 1)

    def test_solde_d_exercice_et_regularisation_du_locataire(self):
        solde = self.solde()
        solde.refresh_from_db()
        # Part locative du solde = 540,00 - 4 x 143,06 = 540,00 - 572,24 = -32,24
        self.assertEqual(solde.part_locative, Decimal("-32.24"))
        self.assertEqual(solde.depense.montant, Decimal("-32.24"))
        # Non récupérable du solde = -35,40 - (-32,24) = -3,16 (exercice 2025)
        self.assertEqual(solde.charge.montant, Decimal("-3.16"))
        self.assertEqual(solde.charge.annee, 2025)
        self.assertIsNone(solde.charge_fonds)
        # Dépenses réparties de l'exercice = exactement le locatif réel du syndic
        total = sum(d.montant for d in Depense.objects.filter(immeuble=self.immeuble))
        self.assertEqual(total, Decimal("540.00"))
        # Non récupérable 2025 : 4 x 104,96 - 3,16 = 416,68 ; fonds de travaux 4 x 11,86 = 47,44
        frais = ChargeFiscale.objects.filter(immeuble=self.immeuble, annee=2025, type_charge='FRAIS_COPROPRIETE')
        self.assertEqual(sum(c.montant for c in frais), Decimal("416.68"))
        fonds = ChargeFiscale.objects.filter(immeuble=self.immeuble, type_charge='FONDS_TRAVAUX')
        self.assertEqual(sum(c.montant for c in fonds), Decimal("47.44"))

        # Locataire présent toute l'année : charges réelles 540,00 ; provisions 12 x 40 = 480 ; reste 60,00
        r = self.regulariser()
        self.assertEqual(r['total_reel'], Decimal("540.00"))
        self.assertEqual(r['provisions'], Decimal("480.00"))
        self.assertEqual(r['solde'], Decimal("60.00"))
        self.assertEqual(r['avertissements'], [])
        # Le solde est daté de mars 2026 mais concerne 2025 : rien dans la régularisation 2026
        self.assertEqual(self.regulariser('2026-01-01', '2026-12-31')['total_reel'], Decimal("0.00"))

    def test_regularisation_avant_le_solde_et_solde_estime(self):
        # Sans solde : provisoire, signalé
        r = self.regulariser()
        self.assertEqual(r['total_reel'], Decimal("572.24"))  # 4 x 143,06
        self.assertIn("provisoires", r['avertissements'][0])
        # Solde sans total locatif réel : même proportion locative que les appels (hors fonds)
        # -35,40 x 572,24 / (1039,52 - 47,44) = -20 257,296 / 992,08 = -20,419 -> -20,42
        solde = self.solde(locatif_reel=None)
        solde.refresh_from_db()
        self.assertEqual(solde.part_locative, Decimal("-20.42"))
        r = self.regulariser()
        self.assertEqual(r['total_reel'], Decimal("551.82"))  # 572,24 - 20,42
        self.assertEqual(len(r['avertissements']), 1)
        self.assertIn("estimée", r['avertissements'][0])

    def test_aide_a_la_declaration_2044(self):
        from core import copropriete
        self.solde()
        aide = copropriete.aide_2044(self.immeuble, 2025)
        # Ligne 229 (2025) : 4 x (259,88 - 11,86) = 4 x 248,02 = 992,08 ; pas de solde reçu en 2025
        self.assertEqual(aide['ligne_229'], Decimal("992.08"))
        self.assertIsNone(aide['ligne_230'])
        self.assertEqual(aide['fonds_travaux'], Decimal("47.44"))
        aide = copropriete.aide_2044(self.immeuble, 2026)
        # 2026 : aucun appel ; solde en faveur du propriétaire, donc rien ligne 229
        self.assertEqual(aide['ligne_229'], Decimal("0"))
        # Ligne 230 (2026) : charges récupérables réelles 540,00 + excédent remboursé 35,40 = 575,40
        self.assertEqual(aide['ligne_230'], Decimal("575.40"))
        # Un solde à payer (complément de charges) compte ligne 229 de l'année où il est payé
        ReleveCopropriete.objects.filter(nature='SOLDE').delete()
        self.solde(montant="20.00", locatif_reel="580.00")
        aide = copropriete.aide_2044(self.immeuble, 2026)
        self.assertEqual(aide['ligne_229'], Decimal("20.00"))
        self.assertEqual(aide['ligne_230'], Decimal("580.00"))  # pas d'excédent

    def test_modification_et_suppression_resynchronisent(self):
        solde = self.solde()
        deuxieme = self.appels[1]
        deuxieme.depense_id = deuxieme.charge_id = None  # objet resté en mémoire, liens inconnus
        deuxieme.part_locative = Decimal("150.00")
        deuxieme.save()
        self.assertEqual(Depense.objects.count(), 5)    # 4 appels + le solde : aucune dépense en double
        self.assertEqual(ChargeFiscale.objects.filter(type_charge='FRAIS_COPROPRIETE').count(), 5)
        deuxieme.refresh_from_db()
        solde.refresh_from_db()
        self.assertEqual(deuxieme.depense.montant, Decimal("150.00"))
        self.assertEqual(deuxieme.charge.montant, Decimal("98.02"))     # 259,88 - 11,86 - 150,00
        self.assertEqual(solde.part_locative, Decimal("-39.18"))         # 540 - (3 x 143,06 + 150) = 540 - 579,18

        premier = self.appels[0]
        premier.refresh_from_db()
        fiches = (premier.depense_id, premier.charge_id, premier.charge_fonds_id)
        premier.delete()
        self.assertFalse(Depense.objects.filter(pk=fiches[0]).exists())
        self.assertFalse(ChargeFiscale.objects.filter(pk__in=fiches[1:]).exists())
        solde.refresh_from_db()
        # Reste les appels 2 à 4 : 540 - (150,00 + 2 x 143,06) = 540 - 436,12 = 103,88
        self.assertEqual(solde.part_locative, Decimal("103.88"))

    def test_controles_de_saisie(self):
        def erreur(**valeurs):
            donnees = dict(immeuble=self.immeuble, nature='PROVISION', date=date(2026, 1, 5),
                           date_debut=date(2026, 1, 1), date_fin=date(2026, 3, 31), montant=Decimal("100"))
            donnees.update(valeurs)
            with self.assertRaises(ValidationError) as ctx:
                ReleveCopropriete(**donnees).full_clean()
            return set(ctx.exception.message_dict)

        self.assertEqual(erreur(part_locative=Decimal("95"), fonds_travaux=Decimal("10")), {'part_locative'})
        self.assertEqual(erreur(fonds_travaux=Decimal("120")), {'fonds_travaux'})
        self.assertEqual(erreur(montant=Decimal("-5")), {'montant'})
        self.assertEqual(erreur(date_fin=date(2025, 12, 31)), {'date_fin'})
        self.solde()
        self.assertEqual(erreur(nature='SOLDE', date_debut=date(2025, 1, 1), date_fin=date(2025, 12, 31)),
                         {'date_debut'})                                  # un seul solde par exercice
        self.assertEqual(erreur(nature='SOLDE', date_debut=date(2026, 1, 1), date_fin=date(2026, 12, 31),
                                fonds_travaux=Decimal("5")), {'fonds_travaux'})

    def test_bien_hors_comptable(self):
        from core import comptable

        def lignes():
            return [l for l in comptable.contenu(2025, 1)['depenses_et_charges_sans_piece']
                    if l['immeuble'] == self.immeuble.nom]

        self.assertEqual(len(lignes()), 3)  # dépense locative + charge + fonds de travaux du 1er appel
        self.proprietaire.suivi_comptable = False
        self.proprietaire.save()
        self.assertEqual(lignes(), [])

    def test_ecrans(self):
        base = f'/app/immeubles/{self.immeuble.pk}'
        self.assertContains(self.client.get(f'{base}/copropriete/creer/'), 'Appel du syndic')
        self.assertContains(self.client.get(f'{base}/copropriete/creer/?nature=SOLDE'), "Solde de l&#x27;exercice")
        reponse = self.client.post(f'{base}/copropriete/creer/', {
            'immeuble': self.immeuble.pk, 'nature': 'SOLDE', 'date': '2026-03-20', 'date_debut': '2025-01-01',
            'date_fin': '2025-12-31', 'montant': '-35.40', 'part_locative': '999', 'locatif_reel_exercice': '540'})
        self.assertEqual(reponse.status_code, 204, reponse.content.decode()[:2000])  # enregistré, modale fermée
        solde = ReleveCopropriete.objects.get(nature='SOLDE')
        self.assertEqual(solde.part_locative, Decimal("-32.24"))  # calculée, la saisie est ignorée

        html = self.client.get(f'{base}/tab/charges/?annee=2026').content.decode()
        self.assertIn('Copropriété 2026', html)
        self.assertIn('575,40', html)                              # ligne 230
        html = self.client.get(f'{base}/tab/charges/?annee=2025').content.decode()
        self.assertIn('992,08', html)                              # ligne 229
        self.assertIn('relevé de copropriété', html)

        # Les fiches créées par un relevé se modifient par le relevé
        self.assertContains(self.client.get(f'/app/depenses/{solde.depense_id}/modifier/'),
                            'Modifier le relevé de copropriété')
        self.assertContains(self.client.get(f'/app/charges-fiscales/{solde.charge_id}/modifier/'),
                            'Modifier le relevé de copropriété')
        reponse = self.client.post(f'/app/depenses/{solde.depense_id}/supprimer/')
        self.assertFalse(ReleveCopropriete.objects.filter(pk=solde.pk).exists())

        # Bien sans relevé : simple lien
        autre = Immeuble.objects.create(proprietaire=self.proprietaire, nom="Autre", adresse="x", ville="y",
                                        code_postal="1")
        html = self.client.get(f'/app/immeubles/{autre.pk}/tab/charges/').content.decode()
        self.assertIn('Bien en copropriété ?', html)
        self.assertNotIn('Ligne 229', html)


class CasDeReferenceTests(BaseFixture):
    """Montants attendus calculés À LA MAIN (calcul écrit en commentaire), pas recopiés du code.

    Bail commercial trimestriel soumis à la TVA, entré le 1er février (trimestres
    février-avril, mai-juillet...), et bail d'habitation mensuel.
    Règle de TVA (confirmée par Mathias, pratique validée par la comptable) : 20 % sur
    loyer + charges, jamais sur l'acompte de taxe foncière.
    """

    def setUp(self):
        super().setUp()
        self.commerce = Bail.objects.create(local=self.local, date_debut=date(2025, 2, 1), frequence_paiement="TRIMESTRIEL",
                                            soumis_tva=True, taux_tva=Decimal("20"), depot_garantie=Decimal("3000"))
        BailTarification.objects.create(bail=self.commerce, date_debut=date(2025, 2, 1), date_fin=date(2025, 3, 31),
                                        loyer_hc=Decimal("3000"), charges=Decimal("300"), taxes=Decimal("250"))
        BailTarification.objects.create(bail=self.commerce, date_debut=date(2025, 4, 1),
                                        loyer_hc=Decimal("3100"), charges=Decimal("300"), taxes=Decimal("250"))
        appart = Local.objects.create(immeuble=self.immeuble, numero_porte="2", surface_m2=Decimal("40"))
        self.habitation = Bail.objects.create(local=appart, date_debut=date(2025, 3, 15), depot_garantie=Decimal("600"))
        BailTarification.objects.create(bail=self.habitation, date_debut=date(2025, 3, 15),
                                        loyer_hc=Decimal("600"), charges=Decimal("50"))

    def test_quittance_mensuelle_d_entree(self):
        # Mars 2025, entrée le 15 : 17 jours sur 31
        m = BailCalculator.calculer_montants_periode(self.habitation, date(2025, 3, 1))
        self.assertEqual(m['loyer_hc'], Decimal("329.03"))   # 600 x 17 / 31 = 329,032
        self.assertEqual(m['charges'], Decimal("27.42"))     # 50 x 17 / 31 = 27,419
        self.assertEqual(m['total'], Decimal("356.45"))

    def test_trimestre_complet_avec_tva(self):
        # Trimestre mai-juillet 2025, tarif d'avril : 3100 + 300 + 250 + TVA 20 % de 3400 = 680
        m = BailCalculator.calculer_montants_periode(self.commerce, date(2025, 5, 1))
        self.assertEqual((m['debut'], m['fin']), (date(2025, 5, 1), date(2025, 7, 31)))
        self.assertEqual(m['montant_tva'], Decimal("680.00"))
        self.assertEqual(m['total'], Decimal("4330.00"))

    def test_revision_en_cours_de_trimestre(self):
        # Trimestre février-avril 2025 = 89 jours ; 59 j (fév.-mars) à 3000 et 30 j (avril) à 3100
        m = BailCalculator.calculer_montants_periode(self.commerce, date(2025, 2, 1))
        self.assertEqual(m['loyer_hc'], Decimal("3033.71"))  # 3000x59/89 + 3100x30/89 = 1988,764 + 1044,944
        self.assertEqual(m['charges'], Decimal("300.00"))
        self.assertEqual(m['taxes'], Decimal("250.00"))
        self.assertEqual(m['montant_tva'], Decimal("666.74"))  # 20 % de 3333,71
        self.assertEqual(m['total'], Decimal("4250.45"))

    def test_debut_de_periode(self):
        self.assertEqual(BailCalculator.debut_periode_paiement(self.commerce, date(2025, 3, 15)), date(2025, 2, 1))
        self.assertEqual(BailCalculator.debut_periode_paiement(self.commerce, date(2026, 1, 31)), date(2025, 11, 1))
        self.assertEqual(BailCalculator.debut_periode_paiement(self.habitation, date(2025, 6, 10)), date(2025, 6, 1))

    def test_solde_de_tout_compte_trimestriel(self):
        from core.pdf_generator import PDFGenerator
        # Sortie le 15/03/2025, trimestre payé en entier (fév.-avril, 89 j) ; dû : 1er fév. au 15 mars = 43 j
        g = PDFGenerator(self.commerce)
        g.generer_solde_tout_compte(date(2025, 3, 15), "PAYE_TOTAL", 0, "")
        r = g.resultat_solde
        # Dû : loyer 3000x43/89 = 1449,44 ; charges 300x43/89 = 144,94 ; taxes 250x43/89 = 120,79 ;
        # TVA 20 % de 1594,38 = 318,88 ; total 2034,05
        self.assertEqual(r['du_jusqu_a_la_sortie'], Decimal("2034.05"))
        # Payé : 4250,45 (trimestre avec la révision d'avril, voir test précédent)
        self.assertEqual(r['periode_complete'], Decimal("4250.45"))
        self.assertEqual(r['impact_derniere_periode'], Decimal("2216.40"))
        self.assertEqual(r['solde'], Decimal("5216.40"))     # dépôt 3000 + trop-perçu

    def test_solde_de_tout_compte_mensuel_non_paye(self):
        from core.pdf_generator import PDFGenerator
        # Sortie le 10/06/2025, juin non payé : 10 j sur 30 -> 200 + 16,67 ; dépôt 600 - 216,67 - 50 de retenue
        g = PDFGenerator(self.habitation)
        g.generer_solde_tout_compte(date(2025, 6, 10), "NON_PAYE", 50, "Menage")
        self.assertEqual(g.resultat_solde['du_jusqu_a_la_sortie'], Decimal("216.67"))
        self.assertEqual(g.resultat_solde['solde'], Decimal("333.33"))


class TvaRegularisationTests(BaseFixture):
    """Bail commercial soumis à la TVA : le propriétaire récupère la TVA des factures sur la part
    du locataire ; régularisation au hors taxe, TVA sur le solde des charges, pas sur les taxes.
    Montants calculés à la main."""

    def setUp(self):
        super().setUp()
        self.bail = Bail.objects.create(local=self.local, date_debut=date(2025, 1, 1), frequence_paiement="TRIMESTRIEL",
                                        soumis_tva=True, taux_tva=Decimal("20"))
        BailTarification.objects.create(bail=self.bail, date_debut=date(2025, 1, 1), loyer_hc=Decimal("3000"),
                                        charges=Decimal("300"), taxes=Decimal("250"))
        self.cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("100"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 6, 1),
                               libelle="Entretien", montant=Decimal("1200"), montant_tva=Decimal("200"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 10, 15),
                               libelle="Taxe fonciere", montant=Decimal("1100"), montant_tva=Decimal("0"),
                               est_une_taxe=True)

    def regulariser(self, enregistrer=False):
        from core.pdf_generator import PDFGenerator
        g = PDFGenerator(self.bail)
        g.generer_regularisation('2025-01-01', '2025-12-31', enregistrer)
        return g.resultat_regularisation

    def test_solde_hors_taxe_et_tva_sur_les_charges_seulement(self):
        r = self.regulariser()
        # Réel HT : entretien 1200 - 200 = 1000 ; taxe foncière 1100 (sans TVA) -> 2100
        self.assertEqual(r['total_reel'], Decimal("2100.00"))
        # Charges : 1000 - 4 x 300 = -200 HT -> TVA -40 ; taxes : 1100 - 4 x 250 = +100 sans TVA
        self.assertEqual(r['tva'], Decimal("-40.00"))
        self.assertEqual(r['solde'], Decimal("-140.00"))   # -200 - 40 + 100 : 140 € à rendre

    def test_sans_tva_le_calcul_reste_ttc(self):
        self.bail.soumis_tva = False
        self.bail.save()
        r = self.regulariser()
        # 1200 + 1100 TTC - 2200 de provisions = 100, sans TVA
        self.assertEqual((r['total_reel'], r['tva'], r['solde']), (Decimal("2300.00"), 0, Decimal("100.00")))

    def test_tva_inconnue_comptee_ttc_et_point_comptable(self):
        from core import comptable
        Depense.objects.filter(libelle="Entretien").update(montant_tva=None)
        r = self.regulariser(enregistrer=True)
        self.assertEqual(r['total_reel'], Decimal("2300.00"))  # 1200 TTC faute de TVA connue
        self.assertEqual(Regularisation.objects.get().montant_tva, r['tva'])
        # Le point comptable du trimestre où elle est faite en reprend la TVA
        aujourd_hui = timezone.localdate()
        contenu = comptable.contenu(aujourd_hui.year, (aujourd_hui.month - 1) // 3 + 1)
        tva_loyers = sum((l["tva"] for l in contenu["loyers_soumis_tva"] if "tva" in l), Decimal("0"))
        self.assertEqual(contenu["regularisations"][0]["tva"], r['tva'])
        self.assertEqual(contenu["total_tva_collectee"], tva_loyers + r['tva'])

    def test_eau_hors_taxe(self):
        from core.eau import CalculEau
        eau = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                            local_du_reste=self.local)
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=eau, date=date(2025, 12, 31), libelle="Eau",
                               montant=Decimal("1100"), montant_tva=Decimal("100"), volume_m3=Decimal("200"),
                               date_debut=date(2025, 1, 1), date_fin=date(2025, 12, 31))
        self.assertEqual(CalculEau(eau, date(2025, 1, 1), date(2025, 12, 31)).prix_affiche(), Decimal("5.5000"))
        self.assertEqual(CalculEau(eau, date(2025, 1, 1), date(2025, 12, 31), hors_taxe=True).prix_affiche(),
                         Decimal("5.0000"))
        # Régularisation : le reste de l'eau (200 m³ x 5 € HT = 1000) s'ajoute aux charges HT
        r = self.regulariser()
        self.assertEqual(r['total_reel'], Decimal("3100.00"))
        self.assertEqual(r['tva'], Decimal("160.00"))       # (2000 - 1200) x 20 %
        self.assertEqual(r['solde'], Decimal("1060.00"))    # 800 + 160 + 100


class RevueDesCalculsTests(ConnecteFixture):
    """Défauts trouvés par la revue complète des calculs (décembre 2026), montants calculés à la main."""

    def setUp(self):
        super().setUp()
        self.cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        QuotePart.objects.create(cle=self.cle, local=self.local, valeur=Decimal("100"))

    def bail(self, debut, fin=None, **options):
        bail = Bail.objects.create(local=self.local, date_debut=debut, date_fin=fin, **options)
        BailTarification.objects.create(bail=bail, date_debut=debut, loyer_hc=Decimal("600"), charges=Decimal("50"))
        return bail

    def regulariser(self, bail, enregistrer=False):
        from core.pdf_generator import PDFGenerator
        generateur = PDFGenerator(Bail.objects.get(pk=bail.pk))
        generateur.generer_regularisation('2025-01-01', '2025-12-31', enregistrer)
        return generateur

    def test_releve_au_prix_fixe_partage_entre_deux_locataires(self):
        """Un relevé qui couvre deux locataires successifs : chacun paie ses jours, pas tout le relevé."""
        eau = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                            prix_unitaire=Decimal("4"))
        Consommation.objects.create(local=self.local, cle_repartition=eau, date_debut=date(2025, 1, 1),
                                    date_releve=date(2025, 12, 31), index_debut=Decimal("0"),
                                    index_fin=Decimal("73"))
        sortant = self.bail(date(2024, 1, 1), date(2025, 6, 30))
        entrant = self.bail(date(2025, 7, 1))
        # 73 m³ sur 365 jours = 0,2 m³/jour à 4 € : 181 jours -> 144,80 € ; 184 jours -> 147,20 €
        self.assertEqual(self.regulariser(sortant).resultat_regularisation['total_reel'], Decimal("144.80"))
        self.assertEqual(self.regulariser(entrant).resultat_regularisation['total_reel'], Decimal("147.20"))

    def test_pas_de_regularisation_pour_un_bail_au_forfait(self):
        from core import documents
        bail = self.bail(date(2025, 1, 1), type_charges='FORFAIT')
        with self.assertRaises(documents.ErreurDocument) as erreur:
            documents.produire_document({'type': 'regularisation', 'bail_id': bail.pk,
                                         'date_debut': '2025-01-01', 'date_fin': '2025-12-31'})
        self.assertIn("forfait", str(erreur.exception))
        self.assertEqual(self.client.post(f'/api/regularisation/{bail.pk}/', {
            'date_debut': '2025-01-01', 'date_fin': '2025-12-31'}).status_code, 400)

    def test_regularisation_deja_payee_puis_recalculee(self):
        bail = self.bail(date(2025, 1, 1))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 6, 1),
                               libelle="Menage", montant=Decimal("700"))
        self.regulariser(bail, enregistrer=True)
        regul = Regularisation.objects.get()
        self.assertEqual(regul.solde, Decimal("100.00"))  # 700 - 12 x 50
        regul.payee = True
        regul.save()
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2025, 9, 1),
                               libelle="Facture oubliee", montant=Decimal("80"))
        generateur = self.regulariser(bail, enregistrer=True)
        regul.refresh_from_db()
        self.assertEqual((regul.solde, regul.payee), (Decimal("180.00"), True))
        self.assertEqual(generateur.solde_regle_modifie, (Decimal("100.00"), Decimal("180.00")))
        self.assertIn("écart à régler : 80,00", regul.notes)

    def test_capital_restant_du_comme_l_echeancier(self):
        """Prêt démarré un 31 : l'échéance du 28 février est bien comptée, et le capital restant dû
        est celui du tableau d'amortissement."""
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="Banque", capital_emprunte=Decimal("120000"),
            taux_interet=Decimal("3.15"), duree_mois=180, date_debut=date(2025, 1, 31))
        CreditGenerator(credit).creer_echeances_en_base()
        credit = CreditImmobilier.objects.get(pk=credit.pk)
        echeances = list(credit.echeances.order_by('numero_echeance'))
        self.assertEqual(echeances[0].date_echeance, date(2025, 2, 28))
        self.assertEqual(credit.get_capital_restant_du_at(date(2025, 2, 27)), Decimal("120000"))
        self.assertEqual(credit.get_capital_restant_du_at(date(2025, 2, 28)), echeances[0].capital_restant_du)
        self.assertEqual(credit.get_capital_restant_du_at(date(2030, 6, 15)),
                         [e for e in echeances if e.date_echeance <= date(2030, 6, 15)][-1].capital_restant_du)
        self.assertEqual(sum(e.capital_rembourse for e in echeances), Decimal("120000"))
        # 1re échéance : intérêts 120000 x 3,15 % / 12 = 315,00
        self.assertEqual(echeances[0].interets, Decimal("315.00"))

    def test_interets_au_demi_centime(self):
        """5175 € à 2,32 % : 5175 x 2,32 / 1200 = 10,005 € exactement -> 10,01 € (et non 10,00)."""
        for type_credit in ('IN_FINE', 'AMORTISSABLE'):
            credit = CreditImmobilier.objects.create(
                immeuble=self.immeuble, nom_banque="Banque", capital_emprunte=Decimal("5175"),
                taux_interet=Decimal("2.32"), duree_mois=24, date_debut=date(2025, 1, 1), type_credit=type_credit)
            self.assertEqual(CreditGenerator(credit).generer_echeancier()[0]['interets'], Decimal("10.01"))
        self.assertEqual(credit.__class__.objects.filter(type_credit='IN_FINE').get().mensualite_hors_assurance,
                         Decimal("10.01"))

    def test_taux_de_vacance_sans_jours_futurs(self):
        """Année en cours : une vacance en cours ne compte que jusqu'à aujourd'hui, et deux vacances
        qui se chevauchent ne comptent pas double."""
        debut_annee = date(self.aujourd_hui.year, 1, 1)
        VacanceLocative.objects.create(local=self.local, date_debut=debut_annee, motif='TRAVAUX')
        VacanceLocative.objects.create(local=self.local, date_debut=debut_annee, date_fin=self.aujourd_hui,
                                       motif='TRAVAUX')
        self.assertAlmostEqual(RatiosCalculator.get_taux_vacance(self.immeuble, self.aujourd_hui.year), 100.0)
        self.assertEqual(RatiosCalculator.get_taux_vacance(self.immeuble, self.aujourd_hui.year + 1), 0)

    def test_loyers_annuels_d_un_bail_trimestriel_comme_les_quittances(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2025, 2, 15), frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(bail=bail, date_debut=date(2025, 2, 15), loyer_hc=Decimal("3000"))
        # Trimestres fév.-avril (89 j, 75 dus), mai-juil., août-oct., nov.-janv. (92 j, 61 en 2025) :
        # 3000 x 75/89 = 2528,09 ; 3000 ; 3000 ; 3000 x 61/92 = 1989,13
        immeuble = Immeuble.objects.get(pk=self.immeuble.pk)
        self.assertEqual(RentabiliteCalculator.get_loyers_annuels(immeuble, 2025), Decimal("10517.22"))
        self.assertEqual(BailCalculator.calculer_montants_periode(bail, date(2025, 2, 1))['loyer_hc'],
                         Decimal("2528.09"))


class AmortissementsEtVacancesTests(ConnecteFixture):

    def test_amortissement(self):
        donnees = {
            'type_bien': 'MOBILIER', 'libelle': 'Cuisine', 'valeur_origine': '7000',
            'date_mise_service': '2024-01-01', 'duree_amortissement': '0',
        }
        url = f'/app/immeubles/{self.immeuble.pk}/amortissements/creer/'
        self.client.post(url, donnees)
        self.assertFalse(Amortissement.objects.exists())  # duree nulle refusee

        donnees['duree_amortissement'] = '7'
        self.client.post(url, donnees)
        amort = Amortissement.objects.get()
        self.assertEqual(amort.dotation_annuelle, Decimal("1000.00"))
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/finances/').content.decode()
        self.assertIn('Cuisine', html)

    def test_vacance(self):
        url = f'/app/immeubles/{self.immeuble.pk}/vacances/creer/'
        self.client.post(url, {'local': self.local.pk, 'date_debut': '2024-01-01',
                               'date_fin': '2024-03-31', 'motif': 'TRAVAUX'})
        self.assertEqual(VacanceLocative.objects.count(), 1)

        # Chevauchement refuse par le modele
        self.client.post(url, {'local': self.local.pk, 'date_debut': '2024-03-01',
                               'motif': 'RECHERCHE'})
        self.assertEqual(VacanceLocative.objects.count(), 1)

        # Local d'un autre immeuble : hors de la liste proposee
        autre = Immeuble.objects.create(nom="Autre", adresse="b", ville="L", code_postal="1")
        local_autre = Local.objects.create(immeuble=autre, numero_porte="X", surface_m2=Decimal("9"))
        self.client.post(url, {'local': local_autre.pk, 'date_debut': '2025-01-01', 'motif': 'AUTRE'})
        self.assertFalse(VacanceLocative.objects.filter(local=local_autre).exists())

        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/tab/locaux/').content.decode()
        self.assertIn('Periodes de vacance', html)
        self.assertIn('Travaux', html)


class TarificationsEtBailTests(ConnecteFixture):

    def setUp(self):
        super().setUp()
        self.bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        self.t1 = BailTarification.objects.create(
            bail=self.bail, date_debut=date(2024, 1, 1), date_fin=date(2024, 6, 30),
            loyer_hc=Decimal("500"),
        )
        self.t2 = BailTarification.objects.create(
            bail=self.bail, date_debut=date(2024, 7, 1), loyer_hc=Decimal("520"),
        )

    def _modifier(self, tarif, **modifs):
        donnees = {
            'date_debut': tarif.date_debut.isoformat(),
            'date_fin': tarif.date_fin.isoformat() if tarif.date_fin else '',
            'loyer_hc': str(tarif.loyer_hc), 'charges': '0', 'taxes': '0',
            'indice_reference': '', 'trimestre_reference': '', 'reason': '', 'notes': '',
        }
        donnees.update(modifs)
        return self.client.post(f'/app/tarifications/{tarif.pk}/modifier/', donnees)

    def test_corriger_une_tarification(self):
        self._modifier(self.t2, loyer_hc='525')
        self.t2.refresh_from_db()
        self.assertEqual(self.t2.loyer_hc, Decimal("525"))

    def test_chevauchement_refuse(self):
        self._modifier(self.t2, date_debut='2024-06-01')
        self.t2.refresh_from_db()
        self.assertEqual(self.t2.date_debut, date(2024, 7, 1))

    def test_alerte_apres_suppression(self):
        self.client.post(f'/app/tarifications/{self.t1.pk}/supprimer/')
        self.assertEqual(self.bail.tarifications.count(), 1)
        alertes = BailCalculator.alertes_tarifications(Bail.objects.get(pk=self.bail.pk))
        self.assertTrue(any('01/01/2024' in a for a in alertes))
        html = self.client.get(f'/app/baux/{self.bail.pk}/tab/info/').content.decode()
        self.assertIn('Tarifications a completer', html)

    def test_supprimer_le_bail(self):
        reponse = self.client.post(f'/app/baux/{self.bail.pk}/supprimer/')
        self.assertEqual(reponse['HX-Redirect'], f'/app/immeubles/{self.immeuble.pk}/?tab=locaux')
        self.assertFalse(Bail.objects.exists())
        self.assertFalse(BailTarification.objects.exists())

    def test_modifier_une_estimation(self):
        est = EstimationValeur.objects.create(
            immeuble=self.immeuble, date_estimation=date(2024, 1, 1), valeur_estimee=Decimal("1"),
        )
        self.client.post(f'/app/estimations/{est.pk}/modifier/', {
            'date_estimation': '2024-01-01', 'valeur_estimee': '250000', 'source': 'AGENT', 'notes': '',
        })
        est.refresh_from_db()
        self.assertEqual(est.valeur_estimee, Decimal("250000"))


class EcheancierTests(ConnecteFixture):

    def test_suivi_des_paiements(self):
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="B", capital_emprunte=Decimal("12000"),
            taux_interet=Decimal("1"), duree_mois=24,
            date_debut=self.aujourd_hui - timedelta(days=200),
        )
        CreditGenerator(credit).creer_echeances_en_base()
        self.assertContains(self.client.get(f'/app/credits/{credit.pk}/'), 'Echeancier')

        self.client.post(f'/app/credits/{credit.pk}/echeances/payer-passees/')
        passees = credit.echeances.filter(date_echeance__lte=self.aujourd_hui)
        self.assertTrue(passees.exists())
        self.assertFalse(passees.filter(payee=False).exists())
        self.assertFalse(credit.echeances.filter(date_echeance__gt=self.aujourd_hui, payee=True).exists())

        premiere = credit.echeances.get(numero_echeance=1)
        self.client.post(f'/app/echeances/{premiere.pk}/basculer/')
        premiere.refresh_from_db()
        self.assertFalse(premiere.payee)
        self.assertIsNone(premiere.date_paiement)
        # Une action qui modifie des donnees n'est pas accessible par un simple lien
        self.assertEqual(self.client.get(f'/app/echeances/{premiere.pk}/basculer/').status_code, 405)


class QuittancesZipTests(ConnecteFixture):

    def _bail(self, porte, debut, frequence='MENSUEL', tarif=True):
        local = Local.objects.create(immeuble=self.immeuble, numero_porte=porte, surface_m2=Decimal("30"))
        bail = Bail.objects.create(local=local, date_debut=debut, frequence_paiement=frequence)
        if tarif:
            BailTarification.objects.create(bail=bail, date_debut=debut, loyer_hc=Decimal("600"))
        Occupant.objects.create(bail=bail, nom=f"Loc{porte}", prenom="X", role='LOCATAIRE')
        return bail

    def test_zip_du_mois(self):
        import zipfile
        from io import BytesIO
        self._bail('A', date(2024, 1, 1))
        self._bail('B', date(2024, 3, 15))                       # entree en cours de mois
        self._bail('C', date(2024, 2, 1), frequence='TRIMESTRIEL')  # trimestre fev-avr : pas en mars
        self._bail('D', date(2024, 1, 1), tarif=False)           # tarif manquant

        reponse = self.client.post(f'/app/immeubles/{self.immeuble.pk}/quittances-zip/', {'mois': '2024-03'})

        self.assertEqual(reponse['Content-Type'], 'application/zip')
        noms = zipfile.ZipFile(BytesIO(reponse.content)).namelist()
        self.assertIn('Quittance_LOCA_A_2024-03.pdf', noms)
        self.assertIn('Quittance_LOCB_B_2024-03.pdf', noms)
        self.assertFalse(any('LOCC' in n for n in noms))
        self.assertIn('ERREURS.txt', noms)

    def test_mois_sans_bail(self):
        reponse = self.client.post(f'/app/immeubles/{self.immeuble.pk}/quittances-zip/', {'mois': '2024-03'})
        self.assertEqual(reponse.status_code, 302)


class MotDePasseTests(ConnecteFixture):

    def test_changement(self):
        self.assertEqual(self.client.get('/app/compte/mot-de-passe/').status_code, 200)
        reponse = self.client.post('/app/compte/mot-de-passe/', {
            'old_password': 'motdepasse-solide-1',
            'new_password1': 'Nouveau-mot-de-passe-2026', 'new_password2': 'Nouveau-mot-de-passe-2026',
        })
        self.assertRedirects(reponse, '/app/')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Nouveau-mot-de-passe-2026'))
        # La session reste ouverte apres le changement
        self.assertEqual(self.client.get('/app/').status_code, 200)


# =============================================================================
# Etape 3 : plus d'interface d'administration Django
# =============================================================================

class SansAdminTests(BaseFixture):

    def test_admin_supprimee(self):
        User.objects.create_superuser('admin', 'a@b.c', 'motdepasse-solide-1')
        self.client.login(username='admin', password='motdepasse-solide-1')
        self.assertEqual(self.client.get('/admin/').status_code, 404)
        self.assertEqual(self.client.get('/admin/login/').status_code, 404)

    def test_pages_pdf_protegees_par_la_connexion_de_l_application(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 1, 1))
        for url in (f'/api/quittance/{bail.pk}/', f'/api/revision_loyer/{bail.pk}/'):
            reponse = self.client.get(url)
            self.assertEqual(reponse.status_code, 302, url)
            self.assertTrue(reponse['Location'].startswith('/app/login/'), url)


class DatesDesFormulairesTests(ConnecteFixture):
    """Les champs <input type="date"> exigent AAAA-MM-JJ : sinon la date s'affiche
    vide et le navigateur bloque l'envoi des formulaires de modification."""

    def test_date_existante_affichee(self):
        bail = Bail.objects.create(local=self.local, date_debut=date(2024, 3, 15))
        html = self.client.get(f'/app/baux/{bail.pk}/modifier/').content.decode()
        self.assertIn('value="2024-03-15"', html)
        self.assertNotIn('15/03/2024', html)

    def test_date_par_defaut_affichee(self):
        html = self.client.get('/app/depenses/ajouter/').content.decode()
        self.assertIn(f'value="{self.aujourd_hui.isoformat()}"', html)

    def test_local_unique_preselectionne(self):
        html = self.client.get(f'/app/immeubles/{self.immeuble.pk}/vacances/creer/').content.decode()
        self.assertIn(f'<option value="{self.local.pk}" selected>', html)


# =============================================================================
# Connecteur Claude (MCP) : connexion OAuth, outils, archives du NAS
# =============================================================================
import base64  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402

from core.models import JetonOAuth  # noqa: E402

RETOUR_CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFICATEUR = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFICATEUR.encode()).digest()).rstrip(b"=").decode()


class McpFixture(BaseFixture):
    """Données de test + parcours de connexion de Claude (comme dans Menus famille)."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('gestionnaire', password='motdepasse-solide-1')
        self.aujourd_hui = timezone.localdate()
        debut = self.aujourd_hui - timedelta(days=500)
        self.bail = Bail.objects.create(local=self.local, date_debut=debut, depot_garantie=Decimal("600"))
        BailTarification.objects.create(
            bail=self.bail, date_debut=debut, loyer_hc=Decimal("600"), charges=Decimal("50"),
            indice_reference=Decimal("140.00"), trimestre_reference="T1 2025",
        )
        Occupant.objects.create(bail=self.bail, nom="Martin", prenom="Claire", role='LOCATAIRE',
                                email="claire@example.com")

        # Archives du NAS simulées dans un dossier temporaire
        self.archives = Path(tempfile.mkdtemp())
        (self.archives / "Residence A" / "Factures").mkdir(parents=True)
        (self.archives / "Residence A" / "Factures" / "edf.pdf").write_bytes(b"%PDF-1.4 existant")
        (self.archives / "Autre bien").mkdir()
        (self.archives / "@eaDir").mkdir()
        self.reglages = override_settings(ARCHIVES_DIR=self.archives)
        self.reglages.enable()

    def tearDown(self):
        self.reglages.disable()
        shutil.rmtree(self.archives, ignore_errors=True)
        super().tearDown()

    def connecter(self):
        """Enregistrement → autorisation → échange du code. Renvoie les jetons."""
        meta = self.client.get("/.well-known/oauth-authorization-server").json()
        r = self.client.post(urlsplit(meta["registration_endpoint"]).path, data=json.dumps(
            {"client_name": "Claude", "redirect_uris": [RETOUR_CLAUDE], "token_endpoint_auth_method": "none"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 201)
        client_id = r.json()["client_id"]
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": RETOUR_CLAUDE, "state": "xyz",
                  "code_challenge": CHALLENGE, "code_challenge_method": "S256", "scope": "gestion"}
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/oauth/autoriser/", params), "Autoriser Claude ?")
        r = self.client.post("/oauth/autoriser/", {**params, "decision": "autoriser"})
        self.client.logout()
        q = parse_qs(urlsplit(r["Location"]).query)
        self.assertEqual(q["state"], ["xyz"])
        r = self.client.post("/oauth/jeton/", {"grant_type": "authorization_code", "code": q["code"][0],
                                               "redirect_uri": RETOUR_CLAUDE, "client_id": client_id,
                                               "code_verifier": VERIFICATEUR})
        self.assertEqual(r.status_code, 200, r.content)
        return {**r.json(), "client_id": client_id}

    def rpc(self, jeton, methode, params=None):
        r = self.client.post("/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": methode,
                                                      "params": params or {}}),
                             content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {jeton}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def outil(self, jeton, nom, **arguments):
        resultat = self.rpc(jeton, "tools/call", {"name": nom, "arguments": arguments})["result"]
        texte = resultat["content"][0]["text"]
        return resultat["isError"], (texte if resultat["isError"] else json.loads(texte))


class McpConnexionTests(McpFixture):

    def test_sans_jeton_claude_est_invite_a_se_connecter(self):
        r = self.client.post("/mcp", data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)
        self.assertIn('resource_metadata="https://testserver/.well-known/oauth-protected-resource/mcp"',
                      r["WWW-Authenticate"])
        r = self.client.post("/mcp", data="{}", content_type="application/json", HTTP_AUTHORIZATION="Bearer faux")
        self.assertIn('error="invalid_token"', r["WWW-Authenticate"])

    def test_parcours_complet_et_liste_des_outils(self):
        jetons = self.connecter()
        init = self.rpc(jetons["access_token"], "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "gestion-locative")
        noms = {t["name"] for t in self.rpc(jetons["access_token"], "tools/list")["result"]["tools"]}
        self.assertEqual(noms, {
            "lire_patrimoine", "lire_immeuble", "lire_bail", "lire_finances", "lister_alertes",
            "preparer_document", "explorer_archives", "definir_dossier_archives",
            "lister_pieces_a_traiter", "lire_piece", "classer_facture", "ignorer_piece", "memoriser_fournisseur",
            "operations_attendues", "classer_document",
            "envoyer_quittance", "regler_quittance_automatique", "lister_envois",
            "preparer_point_comptable", "noter_point_comptable",
            "lister_telechargements_chrome", "importer_telechargements_chrome", "preparer_depot_comptable",
            "decrire_donnees", "lister_objets", "enregistrer_objet", "supprimer_objet",
            "lire_charges", "lire_eau", "lire_copropriete", "classer_releve_copropriete",
            "apercu_rangement_archives",
        })

    def test_renouvellement_du_jeton(self):
        jetons = self.connecter()
        r = self.client.post("/oauth/jeton/", {"grant_type": "refresh_token",
                                               "refresh_token": jetons["refresh_token"],
                                               "client_id": jetons["client_id"]})
        self.rpc(r.json()["access_token"], "ping")
        r = self.client.post("/mcp", data="{}", content_type="application/json",
                             HTTP_AUTHORIZATION=f"Bearer {jetons['access_token']}")
        self.assertEqual(r.status_code, 401)  # l'ancien accès ne sert plus

    def test_autorisation_passe_par_la_connexion_de_l_application(self):
        meta = self.client.post("/oauth/enregistrer/", data=json.dumps({"redirect_uris": [RETOUR_CLAUDE]}),
                                content_type="application/json").json()
        params = {"response_type": "code", "client_id": meta["client_id"], "redirect_uri": RETOUR_CLAUDE,
                  "state": "s", "code_challenge": CHALLENGE, "code_challenge_method": "S256"}
        r = self.client.get("/oauth/autoriser/", params)
        self.assertTrue(r["Location"].startswith("/app/login/?next="))
        self.client.force_login(self.user)
        r = self.client.post("/oauth/autoriser/", {**params, "decision": "refuser"})
        self.assertIn("error=access_denied", r["Location"])

    def test_securite(self):
        # Adresse de retour étrangère, mauvais vérificateur PKCE, origine étrangère
        r = self.client.post("/oauth/enregistrer/", data=json.dumps({"redirect_uris": ["https://pirate.example/cb"]}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        meta = self.client.post("/oauth/enregistrer/", data=json.dumps({"redirect_uris": [RETOUR_CLAUDE]}),
                                content_type="application/json").json()
        self.client.force_login(self.user)
        code = parse_qs(urlsplit(self.client.post("/oauth/autoriser/", {
            "response_type": "code", "client_id": meta["client_id"], "redirect_uri": RETOUR_CLAUDE,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "decision": "autoriser",
        })["Location"]).query)["code"][0]
        r = self.client.post("/oauth/jeton/", {"grant_type": "authorization_code", "code": code,
                                               "redirect_uri": RETOUR_CLAUDE, "client_id": meta["client_id"],
                                               "code_verifier": "w" * 50})
        self.assertEqual(r.json()["error"], "invalid_grant")
        self.client.logout()

        jeton = self.connecter()["access_token"]
        r = self.client.post("/mcp", data="{}", content_type="application/json",
                             HTTP_ORIGIN="https://pirate.example", HTTP_AUTHORIZATION=f"Bearer {jeton}")
        self.assertEqual(r.status_code, 403)

    def test_retirer_une_connexion_depuis_les_reglages(self):
        jeton = self.connecter()["access_token"]
        self.client.force_login(self.user)
        page = self.client.get('/app/reglages/')
        self.assertContains(page, 'https://testserver/mcp')
        self.assertContains(page, 'Retirer')
        self.client.post('/app/reglages/', {'retirer_connexion': JetonOAuth.objects.get().pk})
        self.client.logout()
        r = self.client.post("/mcp", data="{}", content_type="application/json",
                             HTTP_AUTHORIZATION=f"Bearer {jeton}")
        self.assertEqual(r.status_code, 401)


class McpOutilsTests(McpFixture):

    def setUp(self):
        super().setUp()
        self.jeton = self.connecter()["access_token"]

    def test_consultation(self):
        erreur, patrimoine = self.outil(self.jeton, "lire_patrimoine")
        self.assertFalse(erreur)
        local = patrimoine["immeubles"][0]["locaux"][0]
        self.assertEqual(local["bail_en_cours"]["id"], self.bail.pk)
        self.assertEqual(local["bail_en_cours"]["tarif_en_vigueur"]["loyer_hc"], "600.00")

        erreur, bail = self.outil(self.jeton, "lire_bail", bail_id=self.bail.pk)
        self.assertEqual(bail["occupants"][0]["email"], "claire@example.com")
        self.assertEqual(len(bail["tarifications"]), 1)

        erreur, immeuble = self.outil(self.jeton, "lire_immeuble", immeuble_id=self.immeuble.pk)
        self.assertEqual(immeuble["indicateurs"]["loyers_hc_mensuels_en_cours"], "600.00")

        erreur, finances = self.outil(self.jeton, "lire_finances", immeuble_id=self.immeuble.pk)
        self.assertIn("resultat_foncier", finances["bilan_fiscal"])

        cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Generales")
        QuotePart.objects.create(cle=cle, local=self.local, valeur=Decimal("100"))
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=cle, date=date(2025, 5, 1),
                               libelle="Menage", montant=Decimal("250"))
        erreur, charges = self.outil(self.jeton, "lire_charges", immeuble_id=self.immeuble.pk, annee=2025,
                                     local_id=self.local.pk)
        self.assertFalse(erreur, charges)
        self.assertEqual((charges["total_depenses"], charges["local"]["total"]), ("250.00", "250.00"))
        self.assertEqual(charges["depenses"][0]["part_du_local"], "250.00")
        self.assertEqual(charges["non_recuperables"]["total"], "0.00")
        erreur, message = self.outil(self.jeton, "lire_charges", immeuble_id=self.immeuble.pk, local_id=9999)
        self.assertTrue(erreur)

        eau = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau", mode_repartition='CONSOMMATION')
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=eau, date=date(2025, 12, 31), libelle="Eau",
                               montant=Decimal("365"), date_debut=date(2025, 1, 1), date_fin=date(2025, 12, 31),
                               volume_m3=Decimal("100"))
        erreur, resultat = self.outil(self.jeton, "lire_eau", immeuble_id=self.immeuble.pk, annee=2025)
        self.assertFalse(erreur, resultat)
        cle = resultat["cles"][0]
        self.assertEqual((cle["prix_m3"], cle["compteur_general_m3"]), ("3.6500", "100.00"))
        self.assertTrue(any("attribué à aucun local" in a for a in cle["alertes"]))

        erreur, message = self.outil(self.jeton, "lire_bail", bail_id=9999)
        self.assertTrue(erreur)
        self.assertIn("introuvable", message)
        erreur, message = self.outil(self.jeton, "lire_bail", bail_id="1")
        self.assertIn("integer", message)

    def test_alertes(self):
        erreur, resultat = self.outil(self.jeton, "lister_alertes")
        types = {a["type"] for a in resultat["alertes"]}
        self.assertIn("revision_loyer", types)  # tarif de plus d'un an avec indice
        self.assertIn("archives", types)        # aucun dossier choisi

    def test_quittance_et_lien_de_telechargement(self):
        mois = self.aujourd_hui.strftime('%Y-%m')
        erreur, doc = self.outil(self.jeton, "preparer_document", type="quittance",
                                 bail_id=self.bail.pk, mois=[mois])
        self.assertFalse(erreur, doc)
        self.assertEqual(doc["montants"]["periodes"][0]["total"], "650.00")
        self.assertIsNone(doc["archive"])
        copie = DocumentGenere.objects.get(pk=doc["copie_dans_l_application"]["id"])
        self.assertEqual((copie.source, copie.bail, copie.type_document), ("CLAUDE", self.bail, "quittance"))
        erreur, doc2 = self.outil(self.jeton, "preparer_document", type="quittance", bail_id=self.bail.pk,
                                  mois=[mois], conserver=False)
        self.assertIsNone(doc2["copie_dans_l_application"])
        self.assertEqual(DocumentGenere.objects.count(), 1)

        chemin = urlsplit(doc["lien_telechargement"]).path
        self.assertEqual(self.client.get(chemin).status_code, 302)  # connexion exigée
        self.client.force_login(self.user)
        reponse = self.client.get(chemin)
        self.assertEqual(reponse["Content-Type"], "application/pdf")
        self.assertTrue(reponse.content.startswith(b"%PDF"))
        self.assertEqual(self.client.get(chemin[:-5] + "abcd/").status_code, 404)  # jeton falsifié

    def test_regularisation_enregistree_seulement_sur_demande(self):
        annee = self.aujourd_hui.year - 1
        erreur, doc = self.outil(self.jeton, "preparer_document", type="regularisation", bail_id=self.bail.pk,
                                 date_debut=f"{annee}-01-01", date_fin=f"{annee}-12-31")
        self.assertFalse(erreur, doc)
        self.assertIn("solde", doc["montants"])
        self.assertFalse(Regularisation.objects.exists())
        # Le lien ne l'enregistre pas non plus
        self.client.force_login(self.user)
        self.client.get(urlsplit(doc["lien_telechargement"]).path)
        self.assertFalse(Regularisation.objects.exists())

        self.outil(self.jeton, "preparer_document", type="regularisation", bail_id=self.bail.pk,
                   date_debut=f"{annee}-01-01", date_fin=f"{annee}-12-31", enregistrer_regularisation=True)
        self.assertEqual(Regularisation.objects.count(), 1)

    def test_revision_et_erreurs(self):
        erreur, doc = self.outil(self.jeton, "preparer_document", type="revision_loyer", bail_id=self.bail.pk,
                                 nouvel_indice=147, trimestre="T1 2026",
                                 date_application=self.aujourd_hui.isoformat())
        self.assertEqual(doc["montants"]["nouveau_loyer_hc"], "630.00")  # 600 x 147 / 140
        erreur, message = self.outil(self.jeton, "preparer_document", type="quittance",
                                     bail_id=self.bail.pk, mois=["2001-01"])
        self.assertTrue(erreur)
        self.assertIn("en dehors du bail", message)

    def test_archiver_dans_le_dossier_du_bien_seulement(self):
        mois = self.aujourd_hui.strftime('%Y-%m')
        erreur, message = self.outil(self.jeton, "preparer_document", type="quittance", bail_id=self.bail.pk,
                                     mois=[mois], archiver=True)
        self.assertTrue(erreur)
        self.assertIn("Aucun dossier d'archives", message)

        erreur, resultat = self.outil(self.jeton, "definir_dossier_archives", immeuble_id=self.immeuble.pk,
                                      chemin="Residence A/Factures")
        self.assertFalse(erreur, resultat)
        for _ in range(2):
            erreur, doc = self.outil(self.jeton, "preparer_document", type="quittance", bail_id=self.bail.pk,
                                     mois=[mois], archiver=True)
        # Rangée sous <année de la période>/Locataires ; l'existant n'est pas touché
        dossier = self.archives / "Residence A" / "Factures"
        self.assertEqual(sorted(p.name for p in dossier.iterdir()), [mois[:4], "edf.pdf"])
        self.assertTrue(doc["archive"]["chemin"].startswith(f"Residence A/Factures/{mois[:4]}/Locataires/Quittance "))
        # Refaite : nom suffixé « -2 », ou rien de recopié si le PDF est identique octet pour octet
        self.assertIn(len(list((dossier / mois[:4] / "Locataires").iterdir())), (1, 2))
        self.assertEqual((dossier / "edf.pdf").read_bytes(), b"%PDF-1.4 existant")

        # Le fichier archivé s'ouvre depuis l'application (connexion exigée)
        self.client.force_login(self.user)
        reponse = self.client.get(urlsplit(doc["archive"]["lien"]).path + "?" + urlsplit(doc["archive"]["lien"]).query)
        self.assertEqual(reponse["Content-Type"], "application/pdf")

    def test_archives_protegees(self):
        erreur, contenu = self.outil(self.jeton, "explorer_archives")
        self.assertEqual({d["nom"] for d in contenu["dossiers"]}, {"Residence A", "Autre bien"})  # @eaDir masqué
        erreur, contenu = self.outil(self.jeton, "explorer_archives", chemin="Residence A/Factures")
        self.assertEqual(contenu["fichiers"][0]["nom"], "edf.pdf")

        for chemin in ("../", "Residence A/../../etc", "/etc"):
            erreur, message = self.outil(self.jeton, "explorer_archives", chemin=chemin)
            self.assertTrue(erreur, chemin)
        # Lien symbolique qui pointe hors des archives
        dehors = Path(tempfile.mkdtemp())
        os.symlink(dehors, self.archives / "raccourci")
        erreur, message = self.outil(self.jeton, "explorer_archives", chemin="raccourci")
        self.assertTrue(erreur)
        self.assertIn("sort du dossier", message)
        erreur, message = self.outil(self.jeton, "definir_dossier_archives",
                                     immeuble_id=self.immeuble.pk, chemin="raccourci")
        self.assertTrue(erreur)
        shutil.rmtree(dehors)

        # Racine et dossier inexistant refusés comme dossier d'écriture
        for chemin in ("/", "Inexistant"):
            erreur, message = self.outil(self.jeton, "definir_dossier_archives",
                                         immeuble_id=self.immeuble.pk, chemin=chemin)
            self.assertTrue(erreur, chemin)
        self.immeuble.refresh_from_db()
        self.assertEqual(self.immeuble.dossier_archives, "")

    def test_fichier_html_des_archives_telecharge_pas_affiche(self):
        (self.archives / "Autre bien" / "page.html").write_text("<script>alert(1)</script>")
        self.client.force_login(self.user)
        reponse = self.client.get('/app/archives/fichier/', {'chemin': 'Autre bien/page.html'})
        self.assertTrue(reponse['Content-Disposition'].startswith('attachment'))
        self.assertEqual(reponse['Content-Type'], 'application/octet-stream')
        self.assertEqual(self.client.get('/app/archives/fichier/', {'chemin': '../x'}).status_code, 404)

    def test_dossier_choisi_depuis_la_fiche_immeuble(self):
        self.client.force_login(self.user)
        donnees = {'nom': self.immeuble.nom, 'adresse': 'a', 'ville': 'Lyon', 'code_postal': '69001',
                   'regime_fiscal': 'REVENUS_FONCIERS', 'dossier_archives': 'Inexistant'}
        reponse = self.client.post(f'/app/immeubles/{self.immeuble.pk}/modifier/', donnees)
        self.assertContains(reponse, "existe pas")
        donnees['dossier_archives'] = '/Autre bien/'
        self.client.post(f'/app/immeubles/{self.immeuble.pk}/modifier/', donnees)
        self.immeuble.refresh_from_db()
        self.assertEqual(self.immeuble.dossier_archives, 'Autre bien')


class CheminDesArchivesTests(McpFixture):
    """Le dossier d'un bien peut être donné par son chemin complet (NAS ou Windows)."""

    def test_chemin_complet_du_nas_ou_de_windows(self):
        from core import archives
        nom_racine = self.archives.name
        for saisie in (
            f"/volume1/Partage/{nom_racine}/Residence A/Factures",
            f"volume1/Partage/{nom_racine}/Residence A/Factures/",
            f"Z:\\{nom_racine}\\Residence A\\Factures",
            "Residence A/Factures",
        ):
            self.assertEqual(archives.verifier_dossier_ecriture(saisie), "Residence A/Factures", saisie)

    def test_dossier_introuvable_indique_les_dossiers_disponibles(self):
        from core import archives
        with self.assertRaises(archives.ErreurArchives) as erreur:
            archives.verifier_dossier_ecriture("/volume1/Partage/Inexistant/Ailleurs")
        self.assertIn("Residence A", str(erreur.exception))
        with self.assertRaises(archives.ErreurArchives):
            archives.verifier_dossier_ecriture("Residence A/../../etc")

    def test_depuis_la_fiche_immeuble(self):
        self.client.force_login(self.user)
        self.client.post(f'/app/immeubles/{self.immeuble.pk}/modifier/', {
            'nom': self.immeuble.nom, 'adresse': 'a', 'ville': 'Lyon', 'code_postal': '69001',
            'regime_fiscal': 'REVENUS_FONCIERS',
            'dossier_archives': f"/volume1/Partage/{self.archives.name}/Residence A/Factures",
        })
        self.immeuble.refresh_from_db()
        self.assertEqual(self.immeuble.dossier_archives, "Residence A/Factures")


class SauvegardeAutomatiqueTests(TestCase):
    """Sauvegarde de chaque nuit gérée par l'application (planificateur + page Réglages)."""

    def setUp(self):
        import sqlite3
        from core import sauvegardes
        self.dossier = Path(tempfile.mkdtemp())
        self.cible = self.dossier / "sauvegardes"
        self.cible.mkdir()
        base = self.dossier / "db.sqlite3"
        connexion = sqlite3.connect(base)
        connexion.execute("CREATE TABLE t (x INTEGER)")
        connexion.commit()
        connexion.close()
        self.reglages_django = override_settings(SAUVEGARDES_DIR=self.cible, MEDIA_ROOT=self.dossier / "media")
        self.reglages_django.enable()
        self.base = mock.patch.object(sauvegardes, "chemin_base", return_value=base)
        self.base.start()

    def tearDown(self):
        self.base.stop()
        self.reglages_django.disable()
        shutil.rmtree(self.dossier, ignore_errors=True)

    def test_creation_et_nettoyage_des_seules_sauvegardes_de_l_application(self):
        from core import sauvegardes
        for jour in (1, 2, 3):
            sauvegardes.creer_sauvegarde(timezone.make_aware(datetime.datetime(2026, 11, jour, 3, 0)))
        (self.cible / "photo.jpg").write_bytes(b"x")
        (self.cible / "gestion_locative_notes.txt").write_text("a garder")
        noms = [s["nom"] for s in sauvegardes.lister()]
        self.assertEqual(noms[0], "gestion_locative_2026-11-03_0300.tar.gz")
        with tarfile.open(self.cible / noms[0]) as archive:
            self.assertIn("db.sqlite3", archive.getnames())

        # Deux sauvegardes dans la même minute : « -2 » est la plus récente
        sauvegardes.creer_sauvegarde(timezone.make_aware(datetime.datetime(2026, 11, 3, 3, 0)))
        noms = [s["nom"] for s in sauvegardes.lister()]
        self.assertEqual(noms[:2], ["gestion_locative_2026-11-03_0300-2.tar.gz",
                                    "gestion_locative_2026-11-03_0300.tar.gz"])

        self.assertEqual(sauvegardes.nettoyer(3), 1)
        restants = sorted(p.name for p in self.cible.iterdir())
        self.assertEqual(restants, ["gestion_locative_2026-11-02_0300.tar.gz",
                                    "gestion_locative_2026-11-03_0300-2.tar.gz",
                                    "gestion_locative_2026-11-03_0300.tar.gz",
                                    "gestion_locative_notes.txt", "photo.jpg"])

    def test_resultat_note_et_alerte(self):
        from core import sauvegardes
        from core.models import Reglages
        reussite, message = sauvegardes.executer()
        self.assertTrue(reussite, message)
        reglages = Reglages.charger()
        self.assertIsNotNone(reglages.sauvegarde_derniere_reussite)
        self.assertIsNone(sauvegardes.alerte())

        reglages.sauvegarde_derniere_reussite = timezone.now() - timedelta(days=3)
        reglages.save()
        self.assertIn("Dernière sauvegarde réussie", sauvegardes.alerte())

        from core import mcp_outils
        types = {a["type"] for a in mcp_outils.lister_alertes(None)["alertes"]}
        self.assertIn("sauvegarde", types)

    def test_echec_visible(self):
        from core import sauvegardes
        with override_settings(SAUVEGARDES_DIR=self.dossier / "inexistant"):
            reussite, message = sauvegardes.executer()
            self.assertFalse(reussite)
            self.assertIn("pas accessible", message)
            self.assertIn("pas accessible", sauvegardes.alerte())

    def test_planificateur_heure_et_rattrapage(self):
        from core import planificateur
        from core.models import Reglages
        reglages = Reglages.charger()  # 03:00 par défaut
        a = lambda h, m=0: timezone.make_aware(datetime.datetime(2026, 11, 10, h, m))  # noqa: E731

        self.assertTrue(planificateur.sauvegarde_due(reglages, a(2)))  # jamais faite : rattrapage
        reglages.sauvegarde_derniere_tentative = a(2)
        self.assertFalse(planificateur.sauvegarde_due(reglages, a(2, 30)))
        self.assertTrue(planificateur.sauvegarde_due(reglages, a(3, 1)))
        reglages.sauvegarde_derniere_tentative = a(3, 1)
        self.assertFalse(planificateur.sauvegarde_due(reglages, a(23)))
        reglages.sauvegarde_active = False
        self.assertFalse(planificateur.sauvegarde_due(reglages, a(23) + timedelta(days=1)))

        reglages.sauvegarde_active = True
        reglages.sauvegarde_derniere_tentative = None
        reglages.save()
        planificateur.tour()
        self.assertEqual(len(list(self.cible.glob("gestion_locative_*.tar.gz"))), 1)

    def test_page_reglages(self):
        from core.models import Reglages
        User.objects.create_user("gestionnaire", password="motdepasse-solide-1")
        self.client.login(username="gestionnaire", password="motdepasse-solide-1")
        self.assertContains(self.client.get("/app/reglages/"), "Sauvegarder maintenant")

        self.client.post("/app/reglages/", {"sauvegarder_maintenant": "1"})
        nom = next(self.cible.glob("gestion_locative_*.tar.gz")).name
        reponse = self.client.get(f"/app/sauvegardes/{nom}/")
        self.assertTrue(reponse["Content-Disposition"].startswith("attachment"))
        self.assertEqual(self.client.get("/app/sauvegardes/autre.tar.gz/").status_code, 404)

        self.client.post("/app/reglages/", {"enregistrer_sauvegarde": "1", "sauvegarde_active": "on",
                                            "sauvegarde_heure": "04:30", "sauvegarde_nombre_a_garder": "10"})
        reglages = Reglages.charger()
        self.assertEqual((reglages.sauvegarde_heure.hour, reglages.sauvegarde_heure.minute), (4, 30))
        self.assertEqual(reglages.sauvegarde_nombre_a_garder, 10)


# ─── Factures envoyées depuis le téléphone et classées par Claude ────────────

import io  # noqa: E402

from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402

from core.models import Fournisseur, PieceRecue  # noqa: E402


def photo_de_facture(largeur=3000, hauteur=2000, couleur=(250, 250, 240)):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (largeur, hauteur), couleur)
    ImageDraw.Draw(image).rectangle([100, 100, 900, 300], fill=(20, 20, 20))
    sortie = io.BytesIO()
    image.save(sortie, "JPEG", quality=90)
    return sortie.getvalue()


def pdf_de_facture(texte="Facture EDF 123,45 EUR", pages=1):
    from reportlab.pdfgen import canvas
    sortie = io.BytesIO()
    feuille = canvas.Canvas(sortie)
    for numero in range(pages):
        feuille.drawString(100, 750, f"{texte} - page {numero + 1}")
        feuille.showPage()
    feuille.save()
    return sortie.getvalue()


class FacturesFixture(McpFixture):
    """Dossier temporaire pour les fichiers envoyés, et raccourcis d'envoi."""

    def setUp(self):
        super().setUp()
        self.media = Path(tempfile.mkdtemp())
        self.reglages_media = override_settings(MEDIA_ROOT=self.media)
        self.reglages_media.enable()
        self.jeton = self.connecter()["access_token"]
        self.cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Electricite communs")
        self.photo = photo_de_facture()

    def tearDown(self):
        self.reglages_media.disable()
        shutil.rmtree(self.media, ignore_errors=True)
        super().tearDown()

    def envoyer(self, *fichiers, note=""):
        self.client.force_login(self.user)
        return self.client.post("/app/factures/", {"action": "envoyer", "note": note, "fichiers": list(fichiers)},
                                follow=True)

    def piece_photo(self):
        self.envoyer(SimpleUploadedFile("IMG_0001.jpg", self.photo, content_type="image/jpeg"))
        return PieceRecue.objects.get(nom_origine="IMG_0001.jpg")


class FacturesTests(FacturesFixture):

    def test_envoi_depuis_la_page(self):
        self.assertEqual(self.client.get("/app/factures/").status_code, 302)  # connexion exigée
        reponse = self.envoyer(
            SimpleUploadedFile("IMG_0001.jpg", self.photo, content_type="image/jpeg"),
            SimpleUploadedFile("facture.pdf", pdf_de_facture(), content_type="application/pdf"),
            note="chaudiere",
        )
        self.assertContains(reponse, "2 facture(s) reçue(s)")
        self.assertContains(reponse, "À traiter par Claude (2)")
        self.assertEqual(PieceRecue.objects.filter(statut="A_TRAITER", note="chaudiere").count(), 2)

        # Même fichier renvoyé : pas de doublon. Fichiers invalides : refusés.
        reponse = self.envoyer(
            SimpleUploadedFile("copie.jpg", self.photo, content_type="image/jpeg"),
            SimpleUploadedFile("page.html", b"<script>x</script>", content_type="text/html"),
            SimpleUploadedFile("faux.jpg", b"pas une image", content_type="image/jpeg"),
        )
        self.assertContains(reponse, "déjà été envoyée")
        self.assertContains(reponse, "format non pris en charge")
        self.assertContains(reponse, "pas une image lisible")
        self.assertEqual(PieceRecue.objects.count(), 2)

        # Miniatures (photo et première page du PDF) et compteur du menu
        for piece in PieceRecue.objects.all():
            reponse = self.client.get(f"/app/factures/{piece.pk}/miniature/")
            self.assertEqual(reponse["Content-Type"], "image/jpeg")
            self.assertTrue(reponse.content.startswith(b"\xff\xd8"))
        self.assertContains(self.client.get("/app/"), "Factures")

    def test_claude_regarde_la_photo_et_le_pdf(self):
        photo = self.piece_photo()
        self.envoyer(SimpleUploadedFile("edf.pdf", pdf_de_facture(pages=4), content_type="application/pdf"))
        pdf = PieceRecue.objects.get(nom_origine="edf.pdf")

        erreur, liste = self.outil(self.jeton, "lister_pieces_a_traiter")
        self.assertFalse(erreur, liste)
        self.assertEqual([p["id"] for p in liste["pieces"]], [photo.pk, pdf.pk])
        self.assertEqual(liste["immeubles"][0]["cles_repartition"], [{"id": self.cle.pk, "nom": self.cle.nom}])
        self.assertIn("TAXE_FONCIERE", liste["types_charge_fiscale"])

        # La photo arrive à Claude en image allégée (côté le plus long ≤ 1568 px)
        from PIL import Image
        resultat = self.rpc(self.jeton, "tools/call", {"name": "lire_piece",
                                                       "arguments": {"piece_id": photo.pk}})["result"]
        self.assertFalse(resultat["isError"])
        image = resultat["content"][1]
        self.assertEqual((image["type"], image["mimeType"]), ("image", "image/jpeg"))
        with Image.open(io.BytesIO(base64.b64decode(image["data"]))) as vue:
            self.assertEqual(max(vue.size), 1568)

        # PDF : le texte de toutes les pages et l'image des 3 premières
        resultat = self.rpc(self.jeton, "tools/call", {"name": "lire_piece",
                                                       "arguments": {"piece_id": pdf.pk}})["result"]
        donnees = json.loads(resultat["content"][0]["text"])
        self.assertEqual(donnees["pages_total"], 4)
        self.assertEqual(donnees["pages_montrees"], [1, 2, 3])
        self.assertIn("Facture EDF 123,45 EUR - page 4", donnees["texte_pdf"])
        self.assertEqual(len(resultat["content"]), 4)
        erreur, message = self.outil(self.jeton, "lire_piece", piece_id=pdf.pk, page=9)
        self.assertTrue(erreur)
        self.assertIn("4 page(s)", message)

    def test_classer_enregistre_archive_et_retient_le_fournisseur(self):
        piece = self.piece_photo()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        erreur, alertes = self.outil(self.jeton, "lister_alertes")
        self.assertIn("factures", {a["type"] for a in alertes["alertes"]})

        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=piece.pk, immeuble_id=self.immeuble.pk,
            fournisseur="EDF", date="2026-10-15", montant=123.45, libelle="EDF - Electricite communs",
            destination="depense", cle_repartition_id=self.cle.pk, date_debut="2026-08-01",
            date_fin="2026-09-30", reference_fournisseur="PDL 123", notes_fournisseur="Facture bimestrielle")
        self.assertFalse(erreur, resultat)

        depense = Depense.objects.get(pk=resultat["depense_id"])
        self.assertEqual((depense.montant, depense.cle_repartition, depense.date_fin),
                         (Decimal("123.45"), self.cle, date(2026, 9, 30)))
        piece.refresh_from_db()
        self.assertEqual(depense.justificatif.name, piece.fichier.name)
        self.assertEqual(piece.statut, "TRAITEE")
        self.assertEqual(piece.depense, depense)

        # Copie fidèle dans le dossier du bien, rangée sous 2026/Énergie (EDF), sans toucher à l'existant
        archive = self.archives / resultat["archive"]["chemin"]
        self.assertEqual(resultat["archive"]["chemin"],
                         "Residence A/Factures/2026/Énergie/2026-10-15 EDF - Electricite communs - 123,45 €.jpg")
        self.assertEqual(archive.read_bytes(), self.photo)
        self.assertEqual((self.archives / "Residence A" / "Factures" / "edf.pdf").read_bytes(),
                         b"%PDF-1.4 existant")

        memoire = Fournisseur.objects.get()
        self.assertEqual((memoire.nom, memoire.reference, memoire.immeuble, memoire.cle_repartition,
                          memoire.nombre_factures, memoire.notes),
                         ("EDF", "PDL 123", self.immeuble, self.cle, 1, "Facture bimestrielle"))
        self.assertEqual(memoire.type_archive, "energie")  # le dossier reconnu est retenu
        self.assertEqual(resultat["fournisseur_memorise"]["type_archive"], "energie")
        self.assertEqual(resultat["reste_a_traiter"], 0)

        # Déjà traitée : on ne la classe pas deux fois
        erreur, message = self.outil(self.jeton, "classer_facture", piece_id=piece.pk,
                                     immeuble_id=self.immeuble.pk, fournisseur="EDF", date="2026-10-15",
                                     montant=1, libelle="x", destination="archive")
        self.assertTrue(erreur)
        self.assertIn("déjà", message)

        # La facture suivante du même fournisseur complète la même ligne de mémoire
        self.envoyer(SimpleUploadedFile("IMG_0002.jpg", photo_de_facture(couleur=(255, 255, 255)),
                                        content_type="image/jpeg"))
        suivante = PieceRecue.objects.get(nom_origine="IMG_0002.jpg")
        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=suivante.pk, immeuble_id=self.immeuble.pk,
            fournisseur="edf", date="2026-12-15", montant=98, libelle="EDF - Electricite communs",
            destination="depense", cle_repartition_id=self.cle.pk, archiver=False)
        self.assertFalse(erreur, resultat)
        memoire.refresh_from_db()
        self.assertEqual((Fournisseur.objects.count(), memoire.nombre_factures, memoire.derniere_facture),
                         (1, 2, date(2026, 12, 15)))

        # Le justificatif s'affiche dans la fiche de l'immeuble et s'ouvre
        reponse = self.client.get(f"/app/immeubles/{self.immeuble.pk}/tab/charges/?annee={depense.date.year}")
        self.assertContains(reponse, depense.justificatif.url)
        self.assertEqual((self.media / depense.justificatif.name).read_bytes(), self.photo)

    def test_rien_n_est_enregistre_a_moitie(self):
        piece = self.piece_photo()
        arguments = dict(piece_id=piece.pk, immeuble_id=self.immeuble.pk, fournisseur="Plombier",
                         date="2026-10-01", montant=250, libelle="Plombier - fuite")
        # Charge à répartir sans clé : refusée (elle ne compterait dans aucune régularisation)
        erreur, message = self.outil(self.jeton, "classer_facture", destination="depense", **arguments)
        self.assertTrue(erreur)
        self.assertIn(f"{self.cle.pk} = {self.cle.nom}", message)
        # Charge fiscale sans type : refusée
        erreur, message = self.outil(self.jeton, "classer_facture", destination="charge_fiscale", **arguments)
        self.assertIn("type_charge_fiscale", message)
        # Archivage impossible (aucun dossier choisi) : la charge créée juste avant est annulée
        erreur, message = self.outil(self.jeton, "classer_facture", destination="charge_fiscale",
                                     type_charge_fiscale="TRAVAUX", **arguments)
        self.assertTrue(erreur)
        self.assertIn("Aucun dossier d'archives", message)
        self.assertFalse(ChargeFiscale.objects.exists())
        self.assertFalse(Fournisseur.objects.exists())
        piece.refresh_from_db()
        self.assertEqual(piece.statut, "A_TRAITER")

    def test_doublons_et_facture_partagee(self):
        piece = self.piece_photo()
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2026, 4, 15),
                               libelle="Taxe ordures", montant=Decimal("180"))
        arguments = dict(piece_id=piece.pk, immeuble_id=self.immeuble.pk, fournisseur="Impots",
                         date="2026-04-15", montant=1200, libelle="Taxe fonciere 2026", destination="les_deux",
                         cle_repartition_id=self.cle.pk, montant_a_repartir=180,
                         type_charge_fiscale="TAXE_FONCIERE", archiver=False)
        erreur, message = self.outil(self.jeton, "classer_facture", **arguments)
        self.assertTrue(erreur)
        self.assertIn("Doublon possible", message)

        erreur, resultat = self.outil(self.jeton, "classer_facture", confirmer_doublon=True, **arguments)
        self.assertFalse(erreur, resultat)
        charge = ChargeFiscale.objects.get(pk=resultat["charge_fiscale_id"])
        self.assertEqual((charge.montant, charge.annee, charge.type_charge),
                         (Decimal("1200.00"), 2026, "TAXE_FONCIERE"))
        self.assertEqual(Depense.objects.get(pk=resultat["depense_id"]).montant, Decimal("180.00"))

        # Supprimer la dépense n'efface pas le fichier, encore utilisé par la pièce et la charge
        self.client.post(f"/app/depenses/{resultat['depense_id']}/supprimer/")
        self.assertFalse(Depense.objects.filter(pk=resultat["depense_id"]).exists())
        self.assertTrue((self.media / charge.justificatif.name).exists())

    def test_ignorer_remettre_supprimer(self):
        piece = self.piece_photo()
        erreur, resultat = self.outil(self.jeton, "ignorer_piece", piece_id=piece.pk, raison="envoi en double")
        self.assertFalse(erreur, resultat)
        piece.refresh_from_db()
        self.assertEqual((piece.statut, piece.resultat), ("IGNOREE", "Ignorée : envoi en double"))
        self.assertContains(self.client.get("/app/factures/"), "Remettre à traiter")

        self.client.post("/app/factures/", {"action": "remettre", "piece": piece.pk})
        piece.refresh_from_db()
        self.assertEqual(piece.statut, "A_TRAITER")

        fichier = self.media / piece.fichier.name
        self.assertTrue(fichier.exists())
        self.client.post("/app/factures/", {"action": "supprimer", "piece": piece.pk})
        self.assertFalse(PieceRecue.objects.exists())
        self.assertFalse(fichier.exists())

    def memoriser(self, **arguments):
        # Appel direct : le paramètre « nom » de l'outil cache celui de self.outil()
        resultat = self.rpc(self.jeton, "tools/call", {"name": "memoriser_fournisseur",
                                                       "arguments": arguments})["result"]
        texte = resultat["content"][0]["text"]
        return resultat["isError"], (texte if resultat["isError"] else json.loads(texte))

    def test_memoriser_fournisseur(self):
        erreur, resultat = self.memoriser(nom="Assureur", immeuble_id=self.immeuble.pk,
                                          destination="charge_fiscale", type_charge_fiscale="ASSURANCE_PNO",
                                          notes="Echeance annuelle en janvier")
        self.assertFalse(erreur, resultat)
        identifiant = resultat["fournisseur"]["id"]
        erreur, resultat = self.memoriser(fournisseur_id=identifiant, reference="Contrat 42")
        self.assertEqual((resultat["fournisseur"]["reference"], resultat["fournisseur"]["notes"]),
                         ("Contrat 42", "Echeance annuelle en janvier"))
        erreur, message = self.memoriser(fournisseur_id=identifiant, cle_repartition_id=9999)
        self.assertTrue(erreur)
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/app/factures/"), "Contrat 42")
        erreur, resultat = self.memoriser(fournisseur_id=identifiant, supprimer=True)
        self.assertFalse(erreur, resultat)
        self.assertFalse(Fournisseur.objects.exists())


# ─── Vérification d'un relevé bancaire ──────────────────────────────────────

from core.models import CreditImmobilier, EcheanceCredit  # noqa: E402,F811


RELEVE_CSV = (
    "Date;Libellé;Débit;Crédit\r\n"
    "03/11/2026;VIR MME MARTIN CLAIRE Loyer réglé;;650,00\r\n"
    "05/11/2026;PRLV EDF;87,30;\r\n"
).encode("cp1252")


class CoproprieteMcpTests(FacturesFixture):
    """Claude enregistre l'appel du syndic lu sur une pièce reçue, puis lit l'aide à la 2044."""

    def test_classer_lire_et_proteger_les_fiches(self):
        piece = self.piece_photo()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        lignes = [
            {"nature": "provision", "date": "2026-01-05", "date_debut": "2026-01-01", "date_fin": "2026-03-31",
             "montant": 259.88, "part_locative": 143.06, "fonds_travaux": 11.86},
            {"nature": "solde", "date": "2026-01-05", "date_debut": "2025-01-01", "date_fin": "2025-12-31",
             "montant": -35.40, "locatif_reel_exercice": 540.00, "part_locative": 999},
        ]
        # Une ligne invalide : rien n'est enregistré
        erreur, message = self.outil(self.jeton, "classer_releve_copropriete", immeuble_id=self.immeuble.pk,
                                     piece_id=piece.pk, lignes=[lignes[0], {**lignes[0], "fonds_travaux": 300}])
        self.assertTrue(erreur)
        self.assertIn("ligne 2", message)
        self.assertFalse(ReleveCopropriete.objects.exists())

        erreur, resultat = self.outil(self.jeton, "classer_releve_copropriete", immeuble_id=self.immeuble.pk,
                                      piece_id=piece.pk, lignes=lignes, syndic="Syndic A")
        self.assertFalse(erreur, resultat)
        appel, solde = resultat["releves"]
        self.assertEqual(appel["non_recuperable"], "104.96")       # 259,88 - 143,06 - 11,86
        self.assertEqual(solde["part_locative"], "540.00")          # aucun appel de 2025 enregistré
        self.assertEqual(solde["non_recuperable"], "-575.40")       # -35,40 - 540,00
        piece.refresh_from_db()
        self.assertEqual(piece.statut, "TRAITEE")
        self.assertEqual(piece.montant, Decimal("224.48"))        # 259,88 - 35,40
        self.assertEqual(ReleveCopropriete.objects.get(pk=appel["id"]).justificatif.name, piece.fichier.name)
        self.assertTrue((self.archives / resultat["archive"]["chemin"]).exists())
        self.assertTrue(resultat["archive"]["chemin"].startswith("Residence A/Factures/2026/Copropriété/2026-01-05 "))
        self.assertEqual(Fournisseur.objects.get(nom="Syndic A").type_archive, "copropriete")

        erreur, liste = self.outil(self.jeton, "lister_pieces_a_traiter", statut="toutes")
        self.assertTrue(liste["immeubles"][0]["en_copropriete"])
        self.assertEqual([f["destination"] for f in liste["fournisseurs_connus"] if f["nom"] == "Syndic A"],
                         ["copropriete"])
        erreur, lecture = self.outil(self.jeton, "lire_copropriete", immeuble_id=self.immeuble.pk, annee=2026)
        self.assertFalse(erreur, lecture)
        self.assertEqual(lecture["declaration_2044"]["ligne_229_provisions_payees"], "248.02")  # 259,88 - 11,86
        self.assertEqual(lecture["declaration_2044"]["ligne_230_regularisation"], "575.40")     # 540 + 35,40
        self.assertEqual(lecture["declaration_2044"]["fonds_travaux_verse"], "11.86")

        # Les fiches créées se modifient par le relevé, pas directement
        erreur, message = self.outil(self.jeton, "enregistrer_objet", type="depense", id=appel["depense_id"],
                                     valeurs={"montant": "1"})
        self.assertTrue(erreur)
        self.assertIn("releve_copropriete", message)
        erreur, message = self.outil(self.jeton, "supprimer_objet", type="charge_fiscale",
                                     id=appel["charge_fiscale_id"], confirmer=True)
        self.assertTrue(erreur)
        erreur, modifie = self.outil(self.jeton, "enregistrer_objet", type="releve_copropriete", id=appel["id"],
                                     valeurs={"part_locative": "150.00"})
        self.assertFalse(erreur, modifie)
        self.assertEqual(Depense.objects.get(pk=appel["depense_id"]).montant, Decimal("150.00"))


class ReleveBancaireTests(FacturesFixture):

    def releve(self, nom="releve_novembre.csv", contenu=RELEVE_CSV):
        self.envoyer(SimpleUploadedFile(nom, contenu, content_type="text/csv"))
        return PieceRecue.objects.get(nom_origine=nom)

    def test_releve_csv_lu_comme_du_texte(self):
        piece = self.releve()
        self.assertTrue(piece.est_texte)
        reponse = self.client.get("/app/factures/")
        self.assertContains(reponse, "releve_novembre.csv")
        self.assertNotContains(reponse, f"/app/factures/{piece.pk}/miniature/")
        self.assertEqual(self.client.get(f"/app/factures/{piece.pk}/miniature/").status_code, 404)

        resultat = self.rpc(self.jeton, "tools/call", {"name": "lire_piece",
                                                       "arguments": {"piece_id": piece.pk}})["result"]
        self.assertEqual(len(resultat["content"]), 1)  # pas d'image
        donnees = json.loads(resultat["content"][0]["text"])
        self.assertEqual(donnees["piece"]["format"], "csv")
        self.assertIn("Loyer réglé;;650,00", donnees["texte_csv"])  # encodage Windows décodé

        # PDF : texte seul sur demande
        self.envoyer(SimpleUploadedFile("releve.pdf", pdf_de_facture("Releve", pages=2),
                                        content_type="application/pdf"))
        pdf = PieceRecue.objects.get(nom_origine="releve.pdf")
        resultat = self.rpc(self.jeton, "tools/call", {"name": "lire_piece", "arguments": {
            "piece_id": pdf.pk, "avec_images": False}})["result"]
        self.assertEqual(len(resultat["content"]), 1)
        self.assertIn("Releve - page 2", json.loads(resultat["content"][0]["text"])["texte_pdf"])

    def test_operations_attendues(self):
        mois = self.aujourd_hui.replace(day=1)
        fin_mois = (mois + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        # Bail trimestriel qui commence en milieu de mois : premier loyer au prorata
        local2 = Local.objects.create(immeuble=self.immeuble, numero_porte="2", surface_m2=Decimal("60"))
        entree = mois + timedelta(days=14)
        bail2 = Bail.objects.create(local=local2, date_debut=entree, frequence_paiement="TRIMESTRIEL")
        BailTarification.objects.create(bail=bail2, date_debut=entree, loyer_hc=Decimal("900"),
                                        charges=Decimal("90"))
        # Bail terminé avant la période : absent
        local3 = Local.objects.create(immeuble=self.immeuble, numero_porte="3", surface_m2=Decimal("30"))
        Bail.objects.create(local=local3, date_debut=date(2020, 1, 1), date_fin=date(2021, 1, 1), actif=False)
        Regularisation.objects.create(bail=self.bail, date_debut=date(2025, 1, 1), date_fin=date(2025, 12, 31),
                                      montant_reel=Decimal("700"), montant_provisions=Decimal("600"),
                                      solde=Decimal("100"))
        Depense.objects.create(immeuble=self.immeuble, date=mois, libelle="EDF", montant=Decimal("87.30"))
        credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="Banque", capital_emprunte=Decimal("100000"),
            taux_interet=Decimal("2"), duree_mois=240, date_debut=mois - timedelta(days=60))
        EcheanceCredit.objects.create(credit=credit, date_echeance=mois + timedelta(days=4), numero_echeance=3,
                                      capital_rembourse=Decimal("350"), interets=Decimal("150"),
                                      assurance=Decimal("0"), capital_restant_du=Decimal("99000"))

        erreur, attendu = self.outil(self.jeton, "operations_attendues", date_debut=mois.isoformat(),
                                     date_fin=fin_mois.isoformat())
        self.assertFalse(erreur, attendu)
        loyers = {l["porte"]: l for l in attendu["credits_attendus"]["loyers"]}
        self.assertEqual(set(loyers), {"1", "2"})
        self.assertEqual(loyers["1"]["montant_attendu"], "650.00")
        self.assertEqual(loyers["1"]["locataires"][0]["nom"], "Martin")
        self.assertTrue(loyers["2"]["prorata"])
        self.assertEqual(loyers["2"]["periode_du"], entree.isoformat())
        self.assertEqual(attendu["credits_attendus"]["regularisations_non_payees"][0]["solde"], "100.00")
        self.assertEqual(attendu["debits_attendus"]["echeances_credit"][0]["montant"], "500.00")
        self.assertEqual(attendu["debits_attendus"]["depenses_enregistrees"][0]["libelle"], "EDF")

        erreur, message = self.outil(self.jeton, "operations_attendues", date_debut="2026-12-01",
                                     date_fin="2026-11-01")
        self.assertTrue(erreur)
        erreur, message = self.outil(self.jeton, "operations_attendues", date_debut="2024-01-01",
                                     date_fin="2026-01-01")
        self.assertIn("un an au plus", message)

    def test_classer_document(self):
        piece = self.releve()
        # Archivage demandé sans dossier choisi : refusé, la pièce reste à traiter
        erreur, message = self.outil(self.jeton, "classer_document", piece_id=piece.pk, resume="Vérifié",
                                     immeuble_id=self.immeuble.pk)
        self.assertTrue(erreur)
        piece.refresh_from_db()
        self.assertEqual(piece.statut, "A_TRAITER")

        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        erreur, resultat = self.outil(self.jeton, "classer_document", piece_id=piece.pk,
                                      resume="Relevé de novembre vérifié : loyer reçu",
                                      immeuble_id=self.immeuble.pk, nom_fichier="2026-11 Releve banque")
        self.assertFalse(erreur, resultat)
        # Relevé : rangé sous l'année écrite au début du nom, dans Banque
        self.assertEqual(resultat["archive"]["chemin"], "Residence A/Factures/2026/Banque/2026-11 Releve banque.csv")
        self.assertEqual((self.archives / resultat["archive"]["chemin"]).read_bytes(), RELEVE_CSV)
        piece.refresh_from_db()
        self.assertEqual(piece.statut, "TRAITEE")
        self.assertIn("loyer reçu", piece.resultat)

        erreur, message = self.outil(self.jeton, "classer_document", piece_id=piece.pk, resume="encore")
        self.assertTrue(erreur)

        # Sans bien : simplement marqué traité
        autre = self.releve("releve_decembre.csv", RELEVE_CSV + b"10/12/2026;VIR;;650,00\r\n")
        erreur, resultat = self.outil(self.jeton, "classer_document", piece_id=autre.pk, resume="Rien à signaler")
        self.assertIsNone(resultat["archive"])



# ─── E-mails : quittances automatiques et rappels ────────────────────────────

import smtplib  # noqa: E402

from django.core import mail  # noqa: E402

from core import envois, planificateur  # noqa: E402
from core.models import EnvoiEmail, Reglages  # noqa: E402


class EmailsTests(McpFixture):

    def setUp(self):
        super().setUp()
        self.jeton = self.connecter()["access_token"]
        self.prefs = Reglages.charger()
        self.prefs.sauvegarde_active = False
        self.prefs.rappels_actifs = False
        self.prefs.save()
        self.periode = self.aujourd_hui.replace(day=1)

    def configurer(self):
        self.prefs.email_adresse = "bailleur@example.com"
        self.prefs.email_nom_expediteur = "Le Bailleur"
        self.prefs.email_mot_de_passe = envois.chiffrer("abcdabcdabcdabcd")
        self.prefs.save()

    def moment(self, decalage=datetime.timedelta(0)):
        return envois.date_prevue(self.prefs, self.periode) + decalage

    def test_reglages_et_mot_de_passe_chiffre(self):
        self.client.force_login(self.user)
        page = self.client.get("/app/reglages/")
        self.assertContains(page, "mot de passe d'application Google")
        # Adresse sans mot de passe : refusée
        donnees = {"enregistrer_email": "1", "email_adresse": "bailleur@example.com", "email_nom_expediteur": "",
                   "mot_de_passe": "", "email_serveur": "smtp.gmail.com", "email_port": "587",
                   "envois_heure": "08:00", "quittances_jour": "5", "quittances_copie": "on",
                   "quittances_message": "Bonjour {prenoms}", "rappels_actifs": "on", "rappels_jour": "0"}
        self.assertContains(self.client.post("/app/reglages/", donnees), "Indiquez le mot de passe")

        self.client.post("/app/reglages/", {**donnees, "mot_de_passe": "abcd efgh ijkl mnop"})
        self.prefs.refresh_from_db()
        self.assertNotIn("abcdefghijklmnop", self.prefs.email_mot_de_passe)  # chiffré
        self.assertEqual(envois.dechiffrer(self.prefs.email_mot_de_passe), "abcdefghijklmnop")
        # Enregistrer sans retaper le mot de passe le garde
        self.client.post("/app/reglages/", {**donnees, "quittances_jour": "10"})
        self.prefs.refresh_from_db()
        self.assertEqual((self.prefs.quittances_jour, envois.dechiffrer(self.prefs.email_mot_de_passe)),
                         (10, "abcdefghijklmnop"))

        reponse = self.client.post("/app/reglages/", {"tester_email": "1"}, follow=True)
        self.assertContains(reponse, "E-mail de test envoyé")
        self.assertEqual(mail.outbox[0].to, ["bailleur@example.com"])
        self.assertTrue(EnvoiEmail.objects.get(type_envoi="TEST").reussi)

        self.client.post("/app/reglages/", {"oublier_mot_de_passe": "1"})
        self.prefs.refresh_from_db()
        self.assertEqual(self.prefs.email_mot_de_passe, "")

    def test_mot_de_passe_illisible_si_la_cle_change(self):
        jeton = envois.chiffrer("secret")
        with override_settings(SECRET_KEY="une-autre-cle-secrete-0123456789"):
            with self.assertRaises(envois.ErreurEnvoi):
                envois.dechiffrer(jeton)

    def test_quittance_automatique_le_jour_prevu(self):
        self.configurer()
        dossier = self.archives / "Residence A" / "Factures"
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        self.bail.quittance_auto = True
        self.bail.save()

        planificateur.tour(self.moment(-datetime.timedelta(minutes=1)))
        self.assertEqual(len(mail.outbox), 0)  # pas encore l'heure

        planificateur.tour(self.moment(datetime.timedelta(minutes=1)))
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual((message.to, message.bcc), (["claire@example.com"], ["bailleur@example.com"]))
        self.assertIn("Quittance de loyer", message.subject)
        self.assertIn("650,00 €", message.body)
        self.assertIn("Bonjour Claire", message.body)
        nom, contenu, type_mime = message.attachments[0]
        self.assertTrue(contenu.startswith(b"%PDF"))
        envoi = EnvoiEmail.objects.get()
        self.assertTrue(envoi.reussi and envoi.automatique)
        self.assertTrue(envoi.chemin_archive.startswith(f"Residence A/Factures/{envoi.periode.year}/Locataires/"))
        self.assertTrue((self.archives / envoi.chemin_archive).is_file())
        self.assertEqual([p.name for p in dossier.iterdir() if p.is_file()], ["edf.pdf"])
        self.assertEqual(DocumentGenere.objects.get().source, "EMAIL")

        # Jamais deux fois la même période ; pas d'envoi tardif au-delà du rattrapage
        planificateur.tour(self.moment(datetime.timedelta(hours=2)))
        self.assertEqual(len(mail.outbox), 1)
        EnvoiEmail.objects.all().delete()
        self.assertEqual(envois.quittances_a_envoyer(self.prefs, self.moment(datetime.timedelta(days=11))), [])

    def test_echec_visible_et_nouvel_essai_plus_tard(self):
        self.configurer()
        self.bail.quittance_auto = True
        self.bail.save()
        refus = smtplib.SMTPAuthenticationError(535, b"refus")

        def tour_a(decalage):
            # Le journal note l'heure réelle : on ramène les essais de ce tour à
            # l'heure simulée (que le test tourne avant ou après le jour prévu).
            dernier = EnvoiEmail.objects.order_by('-pk').values_list('pk', flat=True).first() or 0
            envois.tour(self.prefs, self.moment(decalage))
            EnvoiEmail.objects.filter(pk__gt=dernier).update(cree_le=self.moment(decalage))

        with mock.patch("django.core.mail.EmailMessage.send", side_effect=refus):
            envois.tour(self.prefs, self.moment(datetime.timedelta(minutes=1)))
            self.assertIn("Gmail refuse", EnvoiEmail.objects.get().erreur)
            erreur, alertes = self.outil(self.jeton, "lister_alertes")
            self.assertIn("email", {a["type"] for a in alertes["alertes"]})
            EnvoiEmail.objects.update(cree_le=self.moment(datetime.timedelta(minutes=1)))
            tour_a(datetime.timedelta(minutes=2))  # pause après un échec
            self.assertEqual(EnvoiEmail.objects.count(), 1)
            for heures in (7, 14, 21):
                tour_a(datetime.timedelta(hours=heures))
            self.assertEqual(EnvoiEmail.objects.count(), 3)  # 3 essais au plus
        # Réussite plus tard (envoi à la demande) : l'alerte disparaît
        erreur, resultat = self.outil(self.jeton, "envoyer_quittance", bail_id=self.bail.pk,
                                      mois=self.periode.strftime("%Y-%m"))
        self.assertFalse(erreur, resultat)
        erreur, alertes = self.outil(self.jeton, "lister_alertes")
        self.assertNotIn("email", {a["type"] for a in alertes["alertes"]})

    def test_sans_email_de_locataire(self):
        self.configurer()
        Occupant.objects.update(email="")
        envoi = envois.envoyer_quittance(self.bail, self.periode, self.prefs)
        self.assertFalse(envoi.reussi)
        self.assertIn("Aucun e-mail de locataire", envoi.erreur)
        self.assertEqual(len(mail.outbox), 0)

    def test_rappels_hebdomadaires(self):
        self.configurer()
        self.prefs.rappels_actifs = True
        self.prefs.rappels_jour = self.aujourd_hui.weekday()
        self.prefs.save()
        neuf_heures = timezone.make_aware(datetime.datetime.combine(self.aujourd_hui, datetime.time(9, 0)))
        self.assertTrue(envois.rappels_dus(self.prefs, neuf_heures))
        envois.tour(self.prefs, neuf_heures)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("point(s) à traiter", mail.outbox[0].subject)
        self.assertIn("révision possible", mail.outbox[0].body)
        self.assertFalse(envois.rappels_dus(self.prefs, neuf_heures + datetime.timedelta(hours=3)))
        self.assertTrue(envois.rappels_dus(self.prefs, neuf_heures + datetime.timedelta(days=7)))

    def test_outils_du_connecteur(self):
        erreur, resultat = self.outil(self.jeton, "regler_quittance_automatique", bail_id=self.bail.pk, actif=True)
        self.assertFalse(erreur, resultat)
        self.assertIn("pas encore réglé", resultat["remarques"][0])
        self.bail.refresh_from_db()
        self.assertTrue(self.bail.quittance_auto)
        erreur, alertes = self.outil(self.jeton, "lister_alertes")
        self.assertIn("e-mails n'est pas réglé", " ".join(a["message"] for a in alertes["alertes"]))
        erreur, message = self.outil(self.jeton, "envoyer_quittance", bail_id=self.bail.pk, mois="2026-01")
        self.assertTrue(erreur)

        self.configurer()
        erreur, resultat = self.outil(self.jeton, "envoyer_quittance", bail_id=self.bail.pk,
                                      mois=self.periode.strftime("%Y-%m"))
        self.assertFalse(erreur, resultat)
        self.assertEqual(mail.outbox[0].to, ["claire@example.com"])
        erreur, journal = self.outil(self.jeton, "lister_envois")
        self.assertTrue(journal["envoi_regle"])
        self.assertEqual(journal["baux_en_quittance_automatique"][0]["bail_id"], self.bail.pk)
        self.assertTrue(journal["envois"][0]["envoye"])
        erreur, bail = self.outil(self.jeton, "lire_bail", bail_id=self.bail.pk)
        self.assertTrue(bail["quittance_automatique"])

        self.client.force_login(self.user)
        self.assertContains(self.client.get("/app/reglages/"), "prochain envoi le")
        self.assertContains(self.client.get(f"/app/baux/{self.bail.pk}/modifier/"), "quittance_auto")

    def test_alertes_fin_de_bail_et_regularisation_annuelle(self):
        annee = self.aujourd_hui.year - 1
        cle = CleRepartition.objects.create(immeuble=self.immeuble, nom="Eau")
        Depense.objects.create(immeuble=self.immeuble, cle_repartition=cle, date=date(annee, 6, 1),
                               libelle="Eau", montant=Decimal("300"))
        self.bail.date_fin = self.aujourd_hui + timedelta(days=30)
        self.bail.save()
        erreur, alertes = self.outil(self.jeton, "lister_alertes")
        types = {a["type"] for a in alertes["alertes"]}
        self.assertIn("fin_de_bail", types)
        self.assertIn("regularisation_annuelle", types)

        Regularisation.objects.create(bail=self.bail, date_debut=date(annee, 1, 1), date_fin=date(annee, 12, 31),
                                      montant_reel=Decimal("300"), montant_provisions=Decimal("600"),
                                      solde=Decimal("-300"), payee=True)
        erreur, alertes = self.outil(self.jeton, "lister_alertes")
        self.assertNotIn("regularisation_annuelle", {a["type"] for a in alertes["alertes"]})



# ─── Point trimestriel au comptable ──────────────────────────────────────────

import zipfile  # noqa: E402


class PointComptableTests(FacturesFixture):

    def setUp(self):
        super().setUp()
        # Local commercial soumis à TVA, loyer trimestriel, révisé au 1er février 2026
        local = Local.objects.create(immeuble=self.immeuble, numero_porte="C", surface_m2=Decimal("80"))
        self.bail_tva = Bail.objects.create(local=local, date_debut=date(2025, 10, 1), frequence_paiement="TRIMESTRIEL",
                                            soumis_tva=True, taux_tva=Decimal("20"))
        BailTarification.objects.create(bail=self.bail_tva, date_debut=date(2025, 10, 1), date_fin=date(2026, 1, 31),
                                        loyer_hc=Decimal("3000"), charges=Decimal("0"))
        BailTarification.objects.create(bail=self.bail_tva, date_debut=date(2026, 2, 1), loyer_hc=Decimal("3100"),
                                        charges=Decimal("0"), reason="Révision ILC")
        Occupant.objects.create(bail=self.bail_tva, nom="Commerce", prenom="", role="LOCATAIRE")

        # Une facture payée par le compte perso (février), un relevé (fin mars), une facture d'avril
        facture = self.piece_photo()
        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=facture.pk, immeuble_id=self.immeuble.pk, fournisseur="Plombier",
            date="2026-02-10", montant=120, libelle="Plombier - fuite", destination="charge_fiscale",
            type_charge_fiscale="TRAVAUX", payee_compte_perso=True, archiver=False)
        self.assertFalse(erreur, resultat)
        self.envoyer(SimpleUploadedFile("releve_mars.csv", RELEVE_CSV, content_type="text/csv"))
        releve = PieceRecue.objects.get(nom_origine="releve_mars.csv")
        self.outil(self.jeton, "classer_document", piece_id=releve.pk, resume="Relevé vérifié",
                   date_document="2026-03-31")
        self.envoyer(SimpleUploadedFile("IMG_avril.jpg", photo_de_facture(couleur=(255, 255, 255)),
                                        content_type="image/jpeg"))
        avril = PieceRecue.objects.get(nom_origine="IMG_avril.jpg")
        self.outil(self.jeton, "classer_facture", piece_id=avril.pk, immeuble_id=self.immeuble.pk,
                   fournisseur="EDF", date="2026-04-12", montant=80, libelle="EDF", destination="archive")
        # Une dépense saisie à la main en mars, sans pièce
        Depense.objects.create(immeuble=self.immeuble, date=date(2026, 3, 15), libelle="Eau", montant=Decimal("45.50"))

    def test_point_du_trimestre(self):
        erreur, point = self.outil(self.jeton, "preparer_point_comptable", annee=2026, trimestre=1)
        self.assertFalse(erreur, point)
        self.assertEqual([(f["fournisseur"], f["montant"], f["payee_compte_perso"]) for f in point["factures"]],
                         [("Plombier", "120.00", True)])  # la facture d'avril n'en fait pas partie
        self.assertEqual(len(point["documents"]), 1)
        self.assertEqual(point["depenses_et_charges_sans_piece"][0]["libelle"], "Eau")
        tva = point["loyers_soumis_tva"]
        self.assertEqual(len(tva), 1)  # le trimestre de loyer qui commence en janvier
        self.assertEqual((tva[0]["du"], tva[0]["au"]), ("2026-01-01", "2026-03-31"))
        # (le bail d'exemple de McpFixture peut aussi commencer dans ce trimestre, selon le jour du test)
        nouveau = [n for n in point["nouveaux_loyers"] if n["bail_id"] == self.bail_tva.pk]
        self.assertEqual(nouveau[0]["loyer_hc"], "3100.00")
        self.assertIsNone(point["comptable"])
        self.assertIn("Adresse du comptable", point["remarque_comptable"])

        brouillon = point["brouillon"]
        self.assertEqual(brouillon["objet"], "TVA 1er trimestre 2026")
        self.assertIn("- facture Plombier : 120,00 € (payée par compte perso)", brouillon["texte"])
        self.assertIn("- Eau : 45,50 €", brouillon["texte"])
        self.assertIn("avis d'échéance du loyer Residence A du T1 2026", brouillon["texte"])
        self.assertIn("Nouveaux montants de loyers et charges", brouillon["texte"])

        # Le ZIP : connexion exigée, lien signé
        chemin = urlsplit(point["lien_zip"]).path
        self.client.logout()
        self.assertEqual(self.client.get(chemin).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(chemin[:-4] + "abcd/").status_code, 404)
        reponse = self.client.get(chemin)
        self.assertEqual(reponse["Content-Type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(reponse.content)) as archive:
            noms = archive.namelist()
            self.assertIn("Factures/2026-02-10 Plombier - 120,00 €.jpg", noms)
            self.assertIn("Documents/2026-03-31 releve_mars.csv", noms)
            self.assertTrue(any(n.startswith("Avis d'échéance/") and n.endswith(".pdf") for n in noms))
            self.assertIn("TVA 1er trimestre 2026", archive.read("Point trimestriel.txt").decode())

    def test_rappel_et_mention_compte_perso(self):
        from core.models import Fournisseur
        self.assertTrue(Fournisseur.objects.get(nom="Plombier").payee_compte_perso)
        self.assertTrue(ChargeFiscale.objects.get(type_charge="TRAVAUX").payee_compte_perso)

        with mock.patch("core.mcp_outils.timezone.localdate", return_value=date(2026, 4, 10)):
            erreur, alertes = self.outil(self.jeton, "lister_alertes")
            messages_comptable = [a["message"] for a in alertes["alertes"] if a["type"] == "comptable"]
            self.assertEqual(len(messages_comptable), 1)
            self.assertIn("1er trimestre 2026", messages_comptable[0])

            erreur, resultat = self.outil(self.jeton, "noter_point_comptable", annee=2026, trimestre=1)
            self.assertEqual(resultat["dernier_trimestre_envoye"], "2026-T1")
            erreur, alertes = self.outil(self.jeton, "lister_alertes")
            self.assertNotIn("comptable", {a["type"] for a in alertes["alertes"]})
        erreur, point = self.outil(self.jeton, "preparer_point_comptable", annee=2026, trimestre=1)
        self.assertTrue(point["deja_note_envoye"])
        erreur, message = self.outil(self.jeton, "preparer_point_comptable", annee=2026, trimestre=5)
        self.assertTrue(erreur)

        # Le comptable se règle dans la page Réglages
        donnees = {"enregistrer_email": "1", "email_adresse": "", "email_nom_expediteur": "", "mot_de_passe": "",
                   "email_serveur": "smtp.gmail.com", "email_port": "587", "envois_heure": "08:00",
                   "quittances_jour": "5", "quittances_message": "x", "rappels_jour": "0",
                   "comptable_email": "comptable@example.com", "comptable_nom": "Cabinet"}
        self.client.post("/app/reglages/", donnees)
        erreur, point = self.outil(self.jeton, "preparer_point_comptable", annee=2026, trimestre=1)
        self.assertEqual(point["comptable"], {"email": "comptable@example.com", "nom": "Cabinet"})



# ─── Chrome du NAS : téléchargements et fichiers à déposer ───────────────────

class ChromeDuNasTests(FacturesFixture):

    def setUp(self):
        super().setUp()
        self.echange = Path(tempfile.mkdtemp())
        self.telechargements = self.echange / "Downloads"
        self.depot = self.echange / "a-deposer"
        self.telechargements.mkdir()
        self.depot.mkdir()
        self.reglages_chrome = override_settings(CHROME_TELECHARGEMENTS_DIR=self.telechargements,
                                                 CHROME_DEPOT_DIR=self.depot)
        self.reglages_chrome.enable()

    def tearDown(self):
        self.reglages_chrome.disable()
        shutil.rmtree(self.echange, ignore_errors=True)
        super().tearDown()

    def test_lister_et_importer_les_telechargements(self):
        (self.telechargements / "facture_edf.pdf").write_bytes(pdf_de_facture("EDF"))
        (self.telechargements / "releve.csv").write_bytes(RELEVE_CSV)
        (self.telechargements / "en_cours.pdf.crdownload").write_bytes(b"partiel")
        (self.telechargements / "notes.txt").write_text("x")
        # Dates des fichiers fixées par rapport à l'heure de l'application (et
        # non celle du disque), pour que le test marche quel que soit le jour.
        maintenant = timezone.now().timestamp()
        for fichier in self.telechargements.iterdir():
            os.utime(fichier, (maintenant, maintenant))
        ancien = self.telechargements / "ancien.pdf"
        ancien.write_bytes(pdf_de_facture("Ancien"))
        il_y_a_un_mois = (timezone.now() - timedelta(days=30)).timestamp()
        os.utime(ancien, (il_y_a_un_mois, il_y_a_un_mois))

        erreur, liste = self.outil(self.jeton, "lister_telechargements_chrome")
        self.assertFalse(erreur, liste)
        self.assertEqual(sorted(f["nom"] for f in liste["fichiers"]), ["facture_edf.pdf", "releve.csv"])
        self.assertIsNone(liste["fichiers"][0]["deja_importe_piece_id"])

        erreur, resultat = self.outil(self.jeton, "importer_telechargements_chrome", noms=["facture_edf.pdf"],
                                      note="EDF novembre")
        self.assertFalse(erreur, resultat)
        piece = PieceRecue.objects.get(pk=resultat["importes"][0]["piece_id"])
        self.assertEqual((piece.nom_origine, piece.note, piece.statut), ("facture_edf.pdf", "EDF novembre", "A_TRAITER"))
        self.assertTrue((self.telechargements / "facture_edf.pdf").exists())  # rien n'est retiré de Chrome

        # Déjà reçu : pas de doublon, et la liste le signale
        erreur, resultat = self.outil(self.jeton, "importer_telechargements_chrome", noms=["facture_edf.pdf"])
        self.assertTrue(resultat["importes"][0]["deja"])
        self.assertEqual(PieceRecue.objects.count(), 1)
        erreur, liste = self.outil(self.jeton, "lister_telechargements_chrome")
        deja = {f["nom"]: f["deja_importe_piece_id"] for f in liste["fichiers"]}
        self.assertEqual(deja["facture_edf.pdf"], piece.pk)

        # Impossible de sortir du dossier
        (self.echange / "secret.pdf").write_bytes(pdf_de_facture("Secret"))
        for nom in ("../secret.pdf", "/etc/passwd", "absent.pdf", ".."):
            erreur, message = self.outil(self.jeton, "importer_telechargements_chrome", noms=[nom])
            self.assertTrue(erreur, nom)
        erreur, message = self.outil(self.jeton, "importer_telechargements_chrome", noms=["notes.txt"])
        self.assertIn("format non pris en charge", message)

    def test_preparer_le_depot_du_trimestre(self):
        piece = self.piece_photo()
        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=piece.pk, immeuble_id=self.immeuble.pk, fournisseur="Plombier",
            date="2026-02-10", montant=120, libelle="Plombier", destination="charge_fiscale",
            type_charge_fiscale="TRAVAUX", archiver=False)
        self.assertFalse(erreur, resultat)
        (self.depot / "perso").mkdir()  # dossier qui n'est pas à l'application : jamais touché
        (self.depot / "perso" / "garder.txt").write_text("à garder")

        for _ in range(2):  # refaire remplace la version précédente, sans doublon
            erreur, depot = self.outil(self.jeton, "preparer_depot_comptable", annee=2026, trimestre=1)
            self.assertFalse(erreur, depot)
        self.assertEqual(depot["chemins_pour_le_depot"],
                         ["/app/a-deposer/2026-T1/2026-02-10 Plombier - 120,00 €.jpg"])
        self.assertEqual(sorted(p.name for p in (self.depot / "2026-T1").iterdir()),
                         ["2026-02-10 Plombier - 120,00 €.jpg"])
        self.assertEqual((self.depot / "2026-T1" / "2026-02-10 Plombier - 120,00 €.jpg").read_bytes(), self.photo)
        self.assertEqual((self.depot / "perso" / "garder.txt").read_text(), "à garder")

    def test_dossiers_non_branches(self):
        with override_settings(CHROME_TELECHARGEMENTS_DIR=self.echange / "absent",
                               CHROME_DEPOT_DIR=self.echange / "absent"):
            for nom, arguments in (("lister_telechargements_chrome", {}),
                                   ("preparer_depot_comptable", {"annee": 2026, "trimestre": 1})):
                erreur, message = self.outil(self.jeton, nom, **arguments)
                self.assertTrue(erreur)
                self.assertIn("Chrome du NAS", message)



# ─── Connecteur : créer, modifier, supprimer presque tout ────────────────────

class DonneesGeneriquesTests(McpFixture):

    def setUp(self):
        super().setUp()
        self.jeton = self.connecter()["access_token"]
        self.autre = Immeuble.objects.create(nom="Autre", adresse="2 rue B", ville="Lyon", code_postal="69002")
        self.local_autre = Local.objects.create(immeuble=self.autre, numero_porte="Z", surface_m2=Decimal("20"))

    def appel(self, nom, **arguments):
        # Appel direct (le paramètre « type » des outils ne gêne pas self.outil, mais on reste homogène)
        resultat = self.rpc(self.jeton, "tools/call", {"name": nom, "arguments": arguments})["result"]
        texte = resultat["content"][0]["text"]
        return resultat["isError"], (texte if resultat["isError"] else json.loads(texte))

    def test_decrire(self):
        erreur, types = self.appel("decrire_donnees")
        self.assertFalse(erreur, types)
        self.assertIn("cle_repartition", {t["type"] for t in types["types"]})
        erreur, cle = self.appel("decrire_donnees", type="cle_repartition")
        champs = {c["nom"]: c for c in cle["champs"]}
        self.assertEqual(champs["immeuble"]["type"], "référence")
        self.assertEqual(champs["immeuble"]["vers"], "immeuble")
        self.assertIn("TANTIEMES", champs["mode_repartition"]["choix"])

    def test_cle_de_repartition_et_quote_parts(self):
        erreur, cle = self.appel("enregistrer_objet", type="cle_repartition",
                                 valeurs={"immeuble": self.immeuble.pk, "nom": "Eau froide",
                                          "mode_repartition": "TANTIEMES"})
        self.assertFalse(erreur, cle)
        cle_id = cle["fiche"]["id"]
        erreur, part = self.appel("enregistrer_objet", type="quote_part",
                                  valeurs={"cle": cle_id, "local": self.local.pk, "valeur": 120.5})
        self.assertFalse(erreur, part)
        self.assertEqual(QuotePart.objects.get(pk=part["fiche"]["id"]).valeur, Decimal("120.50"))
        # Un local d'un autre immeuble est refusé
        erreur, message = self.appel("enregistrer_objet", type="quote_part",
                                     valeurs={"cle": cle_id, "local": self.local_autre.pk, "valeur": 10})
        self.assertTrue(erreur)
        self.assertIn("Rien n'a été enregistré", message)
        erreur, liste = self.appel("lister_objets", type="quote_part", filtres={"cle": cle_id})
        self.assertEqual(liste["nombre"], 1)
        # Champ inconnu, type inconnu, filtre inconnu
        for nom, arguments in (("enregistrer_objet", {"type": "local", "valeurs": {"couleur": "bleu"}}),
                               ("lister_objets", {"type": "inexistant"}),
                               ("lister_objets", {"type": "local", "filtres": {"couleur": "bleu"}})):
            erreur, message = self.appel(nom, **arguments)
            self.assertTrue(erreur, message)

    def test_modification_partielle_et_parent_fixe(self):
        erreur, resultat = self.appel("enregistrer_objet", type="local", id=self.local.pk,
                                      valeurs={"surface_m2": 52.3})
        self.assertFalse(erreur, resultat)
        self.local.refresh_from_db()
        self.assertEqual((self.local.surface_m2, self.local.numero_porte, self.local.immeuble),
                         (Decimal("52.30"), "1", self.immeuble))
        self.assertEqual(resultat["champs_modifies"], ["surface_m2"])
        erreur, message = self.appel("enregistrer_objet", type="local", id=self.local.pk,
                                     valeurs={"immeuble": self.autre.pk})
        self.assertTrue(erreur)
        self.assertIn("ne se change pas", message)

    def test_tarifications_sans_chevauchement(self):
        tarif = self.bail.tarifications.get()
        nouveau_debut = self.aujourd_hui.replace(day=1)
        valeurs = {"bail": self.bail.pk, "date_debut": nouveau_debut.isoformat(), "loyer_hc": 630,
                   "charges": 50, "taxes": 0, "reason": "Révision IRL"}
        erreur, message = self.appel("enregistrer_objet", type="tarification", valeurs=valeurs)
        self.assertTrue(erreur)
        self.assertIn("Chevauchement", message)
        # On ferme l'ancienne tarification la veille, puis on crée la nouvelle
        erreur, resultat = self.appel("enregistrer_objet", type="tarification", id=tarif.pk,
                                      valeurs={"date_fin": (nouveau_debut - timedelta(days=1)).isoformat()})
        self.assertFalse(erreur, resultat)
        erreur, resultat = self.appel("enregistrer_objet", type="tarification", valeurs=valeurs)
        self.assertFalse(erreur, resultat)
        self.assertEqual(self.bail.get_tarification_at(self.aujourd_hui).loyer_hc, Decimal("630"))

    def test_credit_et_echeancier(self):
        erreur, credit = self.appel("enregistrer_objet", type="credit", valeurs={
            "immeuble": self.immeuble.pk, "nom_banque": "Banque", "capital_emprunte": 100000,
            "taux_interet": 2, "duree_mois": 120, "date_debut": "2024-01-01", "type_credit": "AMORTISSABLE",
            "assurance_mensuelle": 0})
        self.assertFalse(erreur, credit)
        credit_id = credit["fiche"]["id"]
        self.assertIn("120 échéances", credit["remarque"])
        echeance = EcheanceCredit.objects.filter(credit_id=credit_id).order_by("numero_echeance").first()
        erreur, resultat = self.appel("enregistrer_objet", type="echeance_credit", id=echeance.pk,
                                      valeurs={"payee": True, "date_paiement": "2024-02-01"})
        self.assertFalse(erreur, resultat)
        # Taux modifié : échéancier recalculé, l'échéance payée est conservée
        erreur, resultat = self.appel("enregistrer_objet", type="credit", id=credit_id, valeurs={"taux_interet": 1.5})
        self.assertIn("recalculé", resultat["remarque"])
        erreur, liste = self.appel("lister_objets", type="echeance_credit",
                                   filtres={"credit": credit_id, "payee": True})
        self.assertEqual((liste["nombre"], liste["fiches"][0]["numero_echeance"]), (1, 1))
        erreur, message = self.appel("enregistrer_objet", type="echeance_credit", valeurs={"payee": True})
        self.assertTrue(erreur)

    def test_suppression_en_deux_temps(self):
        erreur, apercu = self.appel("supprimer_objet", type="bail", id=self.bail.pk)
        self.assertFalse(erreur, apercu)
        self.assertFalse(apercu["supprime"])
        self.assertTrue(any("tarification" in nom.lower() for nom in apercu["supprimerait_aussi"]))
        self.assertTrue(Bail.objects.filter(pk=self.bail.pk).exists())
        erreur, resultat = self.appel("supprimer_objet", type="bail", id=self.bail.pk, confirmer=True)
        self.assertTrue(resultat["supprime"])
        self.assertFalse(Bail.objects.filter(pk=self.bail.pk).exists())
        self.assertFalse(BailTarification.objects.filter(bail_id=self.bail.pk).exists())
        erreur, message = self.appel("supprimer_objet", type="echeance_credit", id=1, confirmer=True)
        self.assertTrue(erreur)


# =============================================================================
# Archives rangées par année puis par type (<dossier du bien>/<AAAA>/<Type>/)
# =============================================================================
import unicodedata  # noqa: E402

from core import archives as archives_nas  # noqa: E402
from core import rangement  # noqa: E402


class RangementDesArchivesTests(FacturesFixture):
    """Calcul du chemin d'arrivée et déduction du type, à l'écriture."""

    def setUp(self):
        super().setUp()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        self.dossier = self.archives / "Residence A" / "Factures"

    def memoriser(self, **arguments):
        """memoriser_fournisseur a un paramètre « nom », comme l'aide outil() : appel direct."""
        resultat = self.rpc(self.jeton, "tools/call", {"name": "memoriser_fournisseur", "arguments": arguments})
        texte = resultat["result"]["content"][0]["text"]
        return resultat["result"]["isError"], (texte if resultat["result"]["isError"] else json.loads(texte))

    def ecrire(self, nom, contenu, annee=2026, type_archive='energie'):
        return archives_nas.enregistrer_nouveau_fichier(self.immeuble, nom, contenu, annee=annee,
                                                        type_archive=type_archive)

    def test_chemin_annee_puis_type_sous_dossiers_crees(self):
        chemin = self.ecrire("2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf", b"facture 1")
        self.assertEqual(chemin, "Residence A/Factures/2026/Énergie/2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf")
        self.assertEqual((self.archives / chemin).read_bytes(), b"facture 1")
        self.assertEqual(self.ecrire("x.pdf", b"x", 2024, 'impots'), "Residence A/Factures/2024/Impôts et taxes/x.pdf")
        # L'existant n'est pas touché
        self.assertEqual((self.dossier / "edf.pdf").read_bytes(), b"%PDF-1.4 existant")

    def test_jamais_d_ecrasement_et_pas_de_copie_identique(self):
        premier = self.ecrire("facture.pdf", b"version 1")
        self.assertEqual(self.ecrire("facture.pdf", b"version 2"), premier.replace("facture.pdf", "facture-2.pdf"))
        # Même contenu qu'un fichier déjà là (nom ou nom-2) : rien n'est recopié
        self.assertEqual(self.ecrire("facture.pdf", b"version 1"), premier)
        self.assertEqual(self.ecrire("facture.pdf", b"version 2"), premier.replace("facture.pdf", "facture-2.pdf"))
        self.assertEqual(sorted(p.name for p in (self.dossier / "2026" / "Énergie").iterdir()),
                         ["facture-2.pdf", "facture.pdf"])
        self.assertEqual((self.dossier / "2026" / "Énergie" / "facture.pdf").read_bytes(), b"version 1")

    def test_dossier_existant_reutilise_malgre_casse_et_accents(self):
        # Créé depuis un Mac : accents « décomposés » et minuscules
        (self.dossier / "2026" / unicodedata.normalize('NFD', "énergie")).mkdir(parents=True)
        chemin = self.ecrire("a.pdf", b"a")
        self.assertEqual(len(list((self.dossier / "2026").iterdir())), 1)
        self.assertTrue((self.archives / chemin).is_file())

    def test_refus_type_inconnu_lien_ou_fichier_a_la_place_du_dossier(self):
        with self.assertRaises(archives_nas.ErreurArchives):
            self.ecrire("a.pdf", b"a", type_archive='vacances')
        with self.assertRaises(archives_nas.ErreurArchives):
            self.ecrire("a.pdf", b"a", annee=26)
        (self.dossier / "2025").write_bytes(b"un fichier, pas un dossier")
        with self.assertRaises(archives_nas.ErreurArchives):
            self.ecrire("a.pdf", b"a", annee=2025)
        dehors = Path(tempfile.mkdtemp())
        os.symlink(dehors, self.dossier / "2024")
        with self.assertRaises(archives_nas.ErreurArchives):
            self.ecrire("a.pdf", b"a", annee=2024)
        self.assertEqual(list(dehors.iterdir()), [])
        shutil.rmtree(dehors)

    def test_deduction_du_type(self):
        mots = rangement.type_par_mots_cles
        self.assertEqual(mots("EDF"), 'energie')
        self.assertEqual(mots("Veolia"), 'eau')
        self.assertEqual(mots("Facture d'eau"), 'eau')
        # Mots entiers : « eau » n'est pas dans « bureau » ni « réseau »
        self.assertIsNone(mots("Bureau Veritas"))
        self.assertIsNone(mots("Réseau"))
        self.assertEqual(mots("Taxe foncière 2025"), 'impots')
        self.assertEqual(mots("Appel de fonds T1"), 'copropriete')
        self.assertEqual(mots("Fonds de travaux"), 'copropriete')
        self.assertEqual(mots("Assurance emprunt"), 'assurances')
        self.assertEqual(mots("Électricien"), 'travaux')
        self.assertEqual(mots("Regularisation charges A1 2025-01-01_2025-12-31"), 'locataires')
        # Le fournisseur passe avant le libellé
        self.assertEqual(mots("EDF", "Entretien"), 'energie')

        facture = rangement.type_pour_facture
        self.assertEqual(facture(fournisseur="Inconnu", libelle="Divers"), 'divers')
        self.assertEqual(facture(type_charge='ASSURANCE_PNO', fournisseur="Inconnu"), 'assurances')
        self.assertEqual(facture(type_charge='TAXE_FONCIERE'), 'impots')
        self.assertEqual(facture(volume_m3=Decimal("12"), fournisseur="Régie"), 'eau')
        memoire = Fournisseur(nom="EDF", type_archive='travaux')
        self.assertEqual(facture(memoire=memoire, fournisseur="EDF"), 'travaux')  # la mémoire l'emporte
        self.assertEqual(facture('honoraires', memoire=memoire, fournisseur="EDF"), 'honoraires')  # choix explicite
        self.assertEqual(facture(memoire=Fournisseur(nom="S", destination='COPROPRIETE')), 'copropriete')
        # « Frais de gestion » : frais bancaires d'une banque -> Banque ; sinon Honoraires
        self.assertEqual(facture(type_charge='FRAIS_GESTION', fournisseur="Banque A", libelle="Frais bancaires"),
                         'banque')
        self.assertEqual(facture(type_charge='FRAIS_GESTION', fournisseur="Agence B", libelle="Gestion"),
                         'honoraires')
        # Relevé : l'année qu'il couvre (celui du 5 janvier est le relevé de décembre)
        self.assertEqual(rangement.annee_d_un_releve(date(2026, 1, 5)), 2025)
        self.assertEqual(rangement.annee_d_un_releve(date(2025, 12, 5)), 2025)
        self.assertEqual(rangement.annee_d_un_releve(date(2026, 1, 31)), 2026)
        self.assertEqual(rangement.annee_d_un_releve(date(2025, 4, 2)), 2025)
        with self.assertRaises(archives_nas.ErreurArchives):
            facture('vacances')

        document = rangement.type_pour_document
        self.assertEqual(document(nom_fichier="releve", est_csv=True), 'banque')
        self.assertEqual(document(nom_fichier="2026-11 Relevé", resume="5 loyers reçus"), 'banque')
        self.assertEqual(document(nom_fichier="Avis de taxe foncière"), 'impots')
        self.assertEqual(document(nom_fichier="Scan 12", resume="Courrier reçu"), 'divers')

    def test_memoire_du_fournisseur_et_choix_explicite(self):
        erreur, resultat = self.memoriser(nom="Artisan A", immeuble_id=self.immeuble.pk, type_archive="travaux")
        self.assertFalse(erreur, resultat)
        self.assertEqual(resultat["fournisseur"]["type_archive"], "travaux")
        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=self.piece_photo().pk, immeuble_id=self.immeuble.pk,
            fournisseur="Artisan A", date="2025-06-10", montant=80, libelle="Intervention",
            destination="charge_fiscale", type_charge_fiscale="AUTRES")
        self.assertFalse(erreur, resultat)
        self.assertTrue(resultat["archive"]["chemin"].startswith("Residence A/Factures/2025/Travaux et entretien/"))

        # Fournisseur inconnu sans indice : Divers, et ce repli n'est pas retenu
        self.envoyer(SimpleUploadedFile("IMG_0002.jpg", photo_de_facture(couleur=(255, 255, 255)),
                                        content_type="image/jpeg"))
        piece = PieceRecue.objects.get(nom_origine="IMG_0002.jpg")
        erreur, resultat = self.outil(
            self.jeton, "classer_facture", piece_id=piece.pk, immeuble_id=self.immeuble.pk,
            fournisseur="Societe B", date="2026-02-01", montant=50, libelle="Prestation", destination="archive")
        self.assertFalse(erreur, resultat)
        self.assertIn("/2026/Divers/", resultat["archive"]["chemin"])
        self.assertEqual(Fournisseur.objects.get(nom="Societe B").type_archive, "")

        erreur, message = self.memoriser(nom="X", type_archive="vacances")
        self.assertTrue(erreur)

    def test_releve_de_decembre_date_de_janvier(self):
        erreur, resultat = self.outil(self.jeton, "classer_document", piece_id=self.piece_photo().pk,
                                      resume="Relevé de décembre vérifié", immeuble_id=self.immeuble.pk,
                                      nom_fichier="2026-01-05 Relevé Banque A n°12", date_document="2026-01-05")
        self.assertFalse(erreur, resultat)
        self.assertEqual(resultat["archive"]["chemin"],
                         "Residence A/Factures/2025/Banque/2026-01-05 Relevé Banque A n°12.jpg")

    def test_explorer_par_bien_annee_et_type(self):
        self.ecrire("a.pdf", b"a", 2026, 'eau')
        erreur, contenu = self.outil(self.jeton, "explorer_archives", immeuble_id=self.immeuble.pk)
        self.assertEqual(contenu["chemin"], "Residence A/Factures")
        self.assertEqual([d["nom"] for d in contenu["dossiers"]], ["2026"])
        erreur, contenu = self.outil(self.jeton, "explorer_archives", immeuble_id=self.immeuble.pk, annee=2026,
                                     type_archive="eau")
        self.assertEqual((contenu["chemin"], contenu["fichiers"][0]["nom"]), ("Residence A/Factures/2026/Eau", "a.pdf"))
        erreur, message = self.outil(self.jeton, "explorer_archives", immeuble_id=self.immeuble.pk, annee=2019)
        self.assertTrue(erreur)
        self.assertIn("Pas encore de dossier", message)
        erreur, message = self.outil(self.jeton, "explorer_archives", annee=2026)
        self.assertTrue(erreur)


class MigrationDesArchivesTests(FacturesFixture):
    """Commande ranger_archives : aperçu par défaut, --apply range sans rien supprimer ni écraser."""

    def setUp(self):
        super().setUp()
        self.donnees = Path(tempfile.mkdtemp())
        self.reglages_donnees = override_settings(DOSSIER_DONNEES=self.donnees)
        self.reglages_donnees.enable()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        d = self.dossier = self.archives / "Residence A" / "Factures"
        ancien = datetime.datetime(2023, 6, 1, 12).timestamp()
        fichiers = {
            "2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf": b"edf novembre",
            "Regularisation charges A1 2025-01-01_2025-12-31.pdf": b"regul v1",
            "Regularisation charges A1 2025-01-01_2025-12-31-2.pdf": b"regul v2",
            "Quittance A1 2026-03.pdf": b"quittance mars",
            "copie quittance.pdf": b"quittance mars",
            "scan.pdf": b"scan",
            "2026-10 Releve.csv": b"date;montant",
            "2026-05-02 Artisan A - Intervention - 80,00 €.pdf": b"artisan",
        }
        for nom, contenu in fichiers.items():
            (d / nom).write_bytes(contenu)
        for nom in ("edf.pdf", "scan.pdf", "copie quittance.pdf"):
            os.utime(d / nom, (ancien, ancien))
        # Un dossier personnel et un lien : jamais touchés
        (d / "Anciens").mkdir()
        (d / "Anciens" / "vieux.pdf").write_bytes(b"vieux")
        os.symlink(d / "scan.pdf", d / "raccourci.pdf")
        # Déjà rangé, même nom que l'EDF à ranger mais contenu différent : ne doit pas être écrasé
        (d / "2026" / "Énergie").mkdir(parents=True)
        (d / "2026" / "Énergie" / "2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf").write_bytes(b"autre")
        # Hors du dossier du bien : jamais touché
        (self.archives / "Residence A" / "hors.pdf").write_bytes(b"hors")

        Fournisseur.objects.create(nom="Artisan A", immeuble=self.immeuble, type_archive='travaux')
        self.piece = PieceRecue.objects.create(
            fichier="justificatifs/2026/releve.csv", nom_origine="releve.csv", empreinte="0" * 64,
            statut="TRAITEE", chemin_archive="Residence A/Factures/2026-10 Releve.csv",
            date_document=date(2026, 10, 31),
            resultat="Relevé vérifié — archivé dans « Residence A/Factures/2026-10 Releve.csv »")
        self.envoi = EnvoiEmail.objects.create(
            type_envoi="QUITTANCE", bail=self.bail, periode=date(2026, 3, 1), reussi=True,
            chemin_archive="Residence A/Factures/Quittance A1 2026-03.pdf")

    def tearDown(self):
        self.reglages_donnees.disable()
        shutil.rmtree(self.donnees, ignore_errors=True)
        super().tearDown()

    def contenus(self):
        """Tous les contenus de fichiers (liens exclus), pour vérifier que rien n'a disparu."""
        return sorted(p.read_bytes() for p in self.archives.rglob("*") if p.is_file() and not p.is_symlink())

    def lancer(self, *options):
        sortie = io.StringIO()
        call_command("ranger_archives", *options, stdout=sortie)
        return sortie.getvalue()

    def test_apercu_ne_touche_a_rien(self):
        avant = sorted(str(p) for p in self.archives.rglob("*"))
        texte = self.lancer()
        self.assertEqual(sorted(str(p) for p in self.archives.rglob("*")), avant)
        self.assertIn("APERÇU SEULEMENT", texte)
        self.assertIn("-> 2025/Locataires/Regularisation charges A1 2025-01-01_2025-12-31-2 (doublon probable).pdf",
                      texte)
        self.assertIn("DOUBLON identique à « Quittance A1 2026-03.pdf »", texte)
        self.assertIn("Autres sous-dossiers, laissés tels quels : Anciens\n", texte)  # 2026 = rangement

        erreur, apercu = self.outil(self.jeton, "apercu_rangement_archives")
        self.assertFalse(erreur, apercu)
        self.assertEqual(sorted(str(p) for p in self.archives.rglob("*")), avant)
        self.assertEqual(apercu["totaux"], {"fichiers": 9, "a_verifier": 2, "doublons": 1,
                                            "doublons_probables": 1, "relies_a_l_application": 2})
        nouveaux = {d["ancien"]: d for d in apercu["dossiers"][0]["deplacements"]}
        self.assertEqual(nouveaux["2026-10 Releve.csv"]["nouveau"], "2026/Banque/2026-10 Releve.csv")
        self.assertEqual(nouveaux["2026-10 Releve.csv"]["lie_a"], [f"pièce reçue n° {self.piece.pk}"])
        self.assertEqual(nouveaux["Quittance A1 2026-03.pdf"]["nouveau"], "2026/Locataires/Quittance A1 2026-03.pdf")
        # Doublon identique : rangé à côté de son original
        self.assertEqual(nouveaux["copie quittance.pdf"]["nouveau"], "2026/Locataires/copie quittance (doublon).pdf")
        self.assertEqual(nouveaux["Regularisation charges A1 2025-01-01_2025-12-31.pdf"]["nouveau"],
                         "2025/Locataires/Regularisation charges A1 2025-01-01_2025-12-31.pdf")
        self.assertEqual(nouveaux["2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf"]["nouveau"],
                         "2026/Énergie/2026-11-27 EDF - elec 11_2026 - 87,30 €-2.pdf")
        self.assertTrue(nouveaux["2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf"]["nom_deja_pris"])
        self.assertEqual(nouveaux["2026-05-02 Artisan A - Intervention - 80,00 €.pdf"]["nouveau"],
                         "2026/Travaux et entretien/2026-05-02 Artisan A - Intervention - 80,00 €.pdf")
        # Inconnus : année de modification, Divers (ou type lu dans le nom), à vérifier
        self.assertEqual((nouveaux["scan.pdf"]["nouveau"], nouveaux["scan.pdf"]["a_verifier"]),
                         ("2023/Divers/scan.pdf", True))
        self.assertEqual((nouveaux["edf.pdf"]["nouveau"], nouveaux["edf.pdf"]["a_verifier"]),
                         ("2023/Énergie/edf.pdf", True))

    def test_apply_range_met_a_jour_la_base_sans_rien_perdre(self):
        avant = self.contenus()
        texte = self.lancer("--apply")
        self.assertIn("✅ 9 fichier(s) rangé(s).", texte)
        self.assertEqual(self.contenus(), avant)  # rien de supprimé ni d'écrasé
        d = self.dossier
        # À la racine du dossier : plus que des dossiers (et le lien, laissé tel quel)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["2023", "2025", "2026", "Anciens", "raccourci.pdf"])
        self.assertEqual((d / "Anciens" / "vieux.pdf").read_bytes(), b"vieux")
        self.assertEqual((self.archives / "Residence A" / "hors.pdf").read_bytes(), b"hors")
        self.assertEqual((d / "2026" / "Énergie" / "2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf").read_bytes(),
                         b"autre")
        self.assertEqual((d / "2026" / "Énergie" / "2026-11-27 EDF - elec 11_2026 - 87,30 €-2.pdf").read_bytes(),
                         b"edf novembre")
        self.assertEqual((d / "2025" / "Locataires" /
                          "Regularisation charges A1 2025-01-01_2025-12-31-2 (doublon probable).pdf").read_bytes(),
                         b"regul v2")
        self.assertEqual((d / "2026" / "Locataires" / "copie quittance (doublon).pdf").read_bytes(), b"quittance mars")

        # Les liens de l'application suivent
        self.piece.refresh_from_db()
        self.envoi.refresh_from_db()
        self.assertEqual(self.piece.chemin_archive, "Residence A/Factures/2026/Banque/2026-10 Releve.csv")
        self.assertIn("« Residence A/Factures/2026/Banque/2026-10 Releve.csv »", self.piece.resultat)
        self.assertEqual(self.envoi.chemin_archive, "Residence A/Factures/2026/Locataires/Quittance A1 2026-03.pdf")
        self.assertTrue((self.archives / self.piece.chemin_archive).is_file())

        # Journal des déplacements, pour revenir en arrière à la main si besoin
        journaux = list(self.donnees.glob("rangement_archives_*.txt"))
        self.assertEqual(len(journaux), 1)
        self.assertIn("scan.pdf  ->  Residence A/Factures/2023/Divers/scan.pdf", journaux[0].read_text())

        # Une deuxième fois : plus rien à ranger
        self.assertIn("Rien à ranger.", self.lancer("--apply"))
        self.assertEqual(self.contenus(), avant)

    def test_dossier_en_travers_du_rangement_signale_sans_bloquer(self):
        (self.dossier / "2026" / "Énergie" / "2026-11-27 EDF - elec 11_2026 - 87,30 €.pdf").unlink()
        shutil.rmtree(self.dossier / "2026")
        (self.dossier / "2026").write_bytes(b"un fichier nomme 2026")
        texte = self.lancer()
        self.assertIn("non traité", texte)
        self.assertIn("n'est pas un dossier", texte)

    def test_frais_bancaires_et_releve_de_decembre(self):
        d = self.dossier
        for nom in ("2026-01-30 Banque A - Frais bancaires 01_2026 - 43,10 €.pdf", "2026-01-05 Relevé Banque A n°12.pdf"):
            (d / nom).write_bytes(nom.encode())
        banque = Fournisseur.objects.create(nom="Banque A", immeuble=self.immeuble, destination='CHARGE_FISCALE',
                                            type_charge_fiscale='FRAIS_GESTION')
        charge = ChargeFiscale.objects.create(immeuble=self.immeuble, type_charge='FRAIS_GESTION', annee=2026,
                                              montant=Decimal("43.10"), libelle="Frais bancaires 01_2026")
        PieceRecue.objects.create(
            fichier="justificatifs/2026/frais.pdf", nom_origine="frais.pdf", empreinte="1" * 64, statut="TRAITEE",
            fournisseur=banque, charge_fiscale=charge, date_document=date(2026, 1, 30),
            chemin_archive="Residence A/Factures/2026-01-30 Banque A - Frais bancaires 01_2026 - 43,10 €.pdf")
        PieceRecue.objects.create(
            fichier="justificatifs/2026/releve12.pdf", nom_origine="releve12.pdf", empreinte="2" * 64,
            statut="TRAITEE", date_document=date(2026, 1, 5),
            chemin_archive="Residence A/Factures/2026-01-05 Relevé Banque A n°12.pdf")
        erreur, apercu = self.outil(self.jeton, "apercu_rangement_archives")
        nouveaux = {x["ancien"]: x["nouveau"] for x in apercu["dossiers"][0]["deplacements"]}
        self.assertEqual(nouveaux["2026-01-30 Banque A - Frais bancaires 01_2026 - 43,10 €.pdf"],
                         "2026/Banque/2026-01-30 Banque A - Frais bancaires 01_2026 - 43,10 €.pdf")
        self.assertEqual(nouveaux["2026-01-05 Relevé Banque A n°12.pdf"],
                         "2025/Banque/2026-01-05 Relevé Banque A n°12.pdf")

    def test_base_impossible_a_mettre_a_jour_fichier_remis_en_place(self):
        with mock.patch("core.rangement._mettre_a_jour_la_base", side_effect=RuntimeError("base verrouillée")):
            texte = self.lancer("--apply", "--immeuble", str(self.immeuble.pk))
        self.assertIn("non rangé(s)", texte)
        self.assertIn("ÉCHEC", texte)
        self.assertTrue((self.dossier / "2026-10 Releve.csv").is_file())
        self.assertFalse((self.dossier / "2026" / "Banque" / "2026-10 Releve.csv").exists())
        self.piece.refresh_from_db()
        self.assertEqual(self.piece.chemin_archive, "Residence A/Factures/2026-10 Releve.csv")


# ─── Sauvegarde allégée : justificatifs déjà dans les archives des biens ─────

class SauvegardeAllegeeTests(FacturesFixture):
    """Un justificatif identique à un fichier des archives d'un bien n'est pas recopié
    dans la sauvegarde ; il est listé, et restaurer_justificatifs le remet en place."""

    def setUp(self):
        import sqlite3
        super().setUp()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        self.travail = Path(tempfile.mkdtemp())
        self.cible = self.travail / "sauvegardes"
        self.cible.mkdir()
        base = self.travail / "db.sqlite3"
        connexion = sqlite3.connect(base)
        connexion.execute("CREATE TABLE t (x INTEGER)")
        connexion.commit()
        connexion.close()
        self.reglages_sauvegardes = override_settings(SAUVEGARDES_DIR=self.cible)
        self.reglages_sauvegardes.enable()
        from core import sauvegardes
        self.base = mock.patch.object(sauvegardes, "chemin_base", return_value=base)
        self.base.start()

        # Dans l'application : A a une copie dans les archives du bien, B non,
        # C a la même taille que A mais un autre contenu.
        self.contenu_a, self.contenu_b, self.contenu_c = b"%PDF facture A", b"%PDF facture B !", b"%PDF facture C"
        (self.media / "justificatifs" / "2026").mkdir(parents=True)
        (self.media / "justificatifs_fiscaux").mkdir()
        (self.media / "justificatifs" / "2026" / "piece_a.pdf").write_bytes(self.contenu_a)
        (self.media / "justificatifs" / "2026" / "piece_b.pdf").write_bytes(self.contenu_b)
        (self.media / "justificatifs_fiscaux" / "taxe.pdf").write_bytes(self.contenu_c)
        self.copie_a = self.archives / "Residence A" / "Factures" / "2026" / "Énergie" / "2026-11-27 EDF.pdf"
        self.copie_a.parent.mkdir(parents=True)
        self.copie_a.write_bytes(self.contenu_a)
        # B est copié ailleurs que dans le dossier d'un bien, ou dans un dossier technique : ne compte pas
        (self.archives / "Autre bien" / "b.pdf").write_bytes(self.contenu_b)
        (self.archives / "Residence A" / "Factures" / "@eaDir").mkdir()
        (self.archives / "Residence A" / "Factures" / "@eaDir" / "b.pdf").write_bytes(self.contenu_b)

    def tearDown(self):
        self.base.stop()
        self.reglages_sauvegardes.disable()
        shutil.rmtree(self.travail, ignore_errors=True)
        super().tearDown()

    def sauvegarder(self, alleger=True):
        from core import sauvegardes
        chemin, resultat = sauvegardes.creer_sauvegarde(alleger=alleger)
        with tarfile.open(chemin) as archive:
            noms = set(archive.getnames())
            manifeste = (json.loads(archive.extractfile(sauvegardes.MANIFESTE).read())
                         if sauvegardes.MANIFESTE in noms else None)
        return chemin, resultat, noms, manifeste

    def restaurer(self, source):
        sortie = io.StringIO()
        call_command("restaurer_justificatifs", str(source), stdout=sortie)
        return sortie.getvalue()

    def test_sauvegarde_allegee_puis_restauration(self):
        import hashlib
        chemin, resultat, noms, manifeste = self.sauvegarder()
        self.assertNotIn("media/justificatifs/2026/piece_a.pdf", noms)
        self.assertIn("media/justificatifs/2026/piece_b.pdf", noms)
        self.assertIn("media/justificatifs_fiscaux/taxe.pdf", noms)
        self.assertIn("db.sqlite3", noms)
        self.assertEqual((resultat["nb_justificatifs"], resultat["nb_dans_les_archives"]), (2, 1))
        self.assertEqual(manifeste["dossiers_archives"], ["Residence A/Factures"])
        self.assertEqual(manifeste["fichiers"], [{
            "media": "justificatifs/2026/piece_a.pdf",
            "archive": "Residence A/Factures/2026/Énergie/2026-11-27 EDF.pdf",
            "sha256": hashlib.sha256(self.contenu_a).hexdigest(),
            "taille": len(self.contenu_a),
        }])

        # Sauvegarde complète : tout y est, pas de liste
        complete, resultat_complet, noms_complets, manifeste_complet = self.sauvegarder(alleger=False)
        self.assertIn("media/justificatifs/2026/piece_a.pdf", noms_complets)
        self.assertIsNone(manifeste_complet)
        self.assertEqual(resultat_complet["nb_justificatifs"], 3)
        self.assertIn("rien à recopier", self.restaurer(complete))

        # Perte de l'application : on restaure la sauvegarde allégée...
        shutil.rmtree(self.media)
        with tarfile.open(chemin) as archive:
            archive.extractall(self.travail / "extrait")
        shutil.copytree(self.travail / "extrait" / "media", self.media)
        self.assertFalse((self.media / "justificatifs" / "2026" / "piece_a.pdf").exists())
        # ... puis on remet les justificatifs rangés dans les archives (simple nom de la sauvegarde)
        texte = self.restaurer(chemin.name)
        self.assertIn("✅ 1 recopié(s)", texte)
        self.assertEqual((self.media / "justificatifs" / "2026" / "piece_a.pdf").read_bytes(), self.contenu_a)
        self.assertEqual((self.media / "justificatifs" / "2026" / "piece_b.pdf").read_bytes(), self.contenu_b)
        # Relancer ne change rien ; les archives n'ont pas bougé
        self.assertIn("1 déjà en place", self.restaurer(chemin))
        self.assertEqual(self.copie_a.read_bytes(), self.contenu_a)

    def test_copie_deplacee_retrouvee_par_son_empreinte(self):
        chemin, _, _, _ = self.sauvegarder()
        (self.media / "justificatifs" / "2026" / "piece_a.pdf").unlink()
        ailleurs = self.archives / "Residence A" / "Factures" / "2025" / "Divers"
        ailleurs.mkdir(parents=True)
        self.copie_a.rename(ailleurs / "renomme.pdf")
        self.assertIn("✅ 1 recopié(s)", self.restaurer(chemin))
        self.assertEqual((self.media / "justificatifs" / "2026" / "piece_a.pdf").read_bytes(), self.contenu_a)

        # Déplacée hors du dossier du bien : retrouvée en dernier recours dans toutes les archives
        (self.media / "justificatifs" / "2026" / "piece_a.pdf").unlink()
        (ailleurs / "renomme.pdf").rename(self.archives / "Autre bien" / "a.pdf")
        self.assertIn("✅ 1 recopié(s)", self.restaurer(chemin))

    def test_copie_modifiee_ou_fichier_different_jamais_ecrase(self):
        chemin, _, _, _ = self.sauvegarder()
        (self.media / "justificatifs" / "2026" / "piece_a.pdf").unlink()
        self.copie_a.write_bytes(b"%PDF modifie!")  # même taille, autre contenu
        texte = self.restaurer(chemin)
        self.assertIn("1 introuvable(s)", texte)
        self.assertIn("Residence A/Factures/2026/Énergie/2026-11-27 EDF.pdf", texte)
        self.assertFalse((self.media / "justificatifs" / "2026" / "piece_a.pdf").exists())

        (self.media / "justificatifs" / "2026" / "piece_a.pdf").write_bytes(b"autre version")
        self.assertIn("1 déjà présent(s) avec un autre contenu", self.restaurer(chemin))
        self.assertEqual((self.media / "justificatifs" / "2026" / "piece_a.pdf").read_bytes(), b"autre version")

    def test_liste_lue_sur_l_entree_standard_et_chemins_refuses(self):
        import hashlib
        liste = {"fichiers": [
            {"media": "../../hors_media.pdf", "archive": "Residence A/Factures/2026/Énergie/2026-11-27 EDF.pdf",
             "sha256": hashlib.sha256(self.contenu_a).hexdigest(), "taille": len(self.contenu_a)},
            {"media": "justificatifs/2026/nouveau.pdf", "archive": "../../etc/passwd",
             "sha256": hashlib.sha256(self.contenu_a).hexdigest(), "taille": len(self.contenu_a)},
        ]}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(liste))):
            texte = self.restaurer("-")
        self.assertIn("1 ignoré(s) : chemin invalide", texte)
        self.assertFalse((self.media.parent / "hors_media.pdf").exists())
        # Chemin d'archive refusé : la copie est retrouvée par son empreinte dans le dossier du bien
        self.assertEqual((self.media / "justificatifs" / "2026" / "nouveau.pdf").read_bytes(), self.contenu_a)

    def test_archives_inaccessibles_sauvegarde_complete(self):
        with override_settings(ARCHIVES_DIR=self.travail / "pas_monte"):
            _, resultat, noms, manifeste = self.sauvegarder()
        self.assertIn("media/justificatifs/2026/piece_a.pdf", noms)
        self.assertIsNone(manifeste)
        self.assertEqual(resultat["nb_dans_les_archives"], 0)

    def test_reglage_et_message_de_la_page_reglages(self):
        from core import sauvegardes
        from core.models import Reglages
        reussite, message = sauvegardes.executer()
        self.assertTrue(reussite, message)
        self.assertIn("1 justificatif(s) déjà dans les archives des biens, non recopié(s)", message)

        self.client.force_login(self.user)
        self.assertContains(self.client.get("/app/reglages/"), "Sauvegarde allégée")
        self.client.post("/app/reglages/", {"enregistrer_sauvegarde": "1", "sauvegarde_active": "on",
                                            "sauvegarde_heure": "03:00", "sauvegarde_nombre_a_garder": "30"})
        self.assertFalse(Reglages.charger().sauvegarde_allegee)  # case décochée
        reussite, message = sauvegardes.executer()
        self.assertNotIn("non recopié", message)
        with tarfile.open(self.cible / sauvegardes.lister()[0]["nom"]) as archive:
            self.assertIn("media/justificatifs/2026/piece_a.pdf", archive.getnames())


class JustificatifsDansLesArchivesTests(FacturesFixture):
    """Un justificatif envoyé par un formulaire est aussi copié dans les archives du bien."""

    def setUp(self):
        super().setUp()
        self.immeuble.dossier_archives = "Residence A/Factures"
        self.immeuble.save()
        self.dossier = self.archives / "Residence A" / "Factures"
        self.client.force_login(self.user)

    def nouvelle_depense(self, nom, contenu, **champs):
        donnees = {"immeuble": self.immeuble.pk, "libelle": "Facture EDF", "montant": "87.30",
                   "date": "2026-11-27", "cle_repartition": self.cle.pk,
                   "justificatif": SimpleUploadedFile(nom, contenu, content_type="application/pdf")}
        donnees.update(champs)
        return self.client.post(f"/app/immeubles/{self.immeuble.pk}/depenses/creer/", donnees)

    def test_depense_du_formulaire_copiee_une_seule_fois(self):
        contenu = pdf_de_facture()
        self.assertEqual(self.nouvelle_depense("facture.pdf", contenu).status_code, 204)
        # Clé « Electricite communs » : rangée dans Énergie, à l'année de la facture
        copie = self.dossier / "2026" / "Énergie" / "2026-11-27 Facture EDF - 87,30 €.pdf"
        self.assertEqual(copie.read_bytes(), contenu)
        # Le même fichier pour une autre dépense : pas de deuxième copie
        self.nouvelle_depense("facture.pdf", contenu, libelle="Autre libelle")
        self.assertEqual(len(list((self.dossier / "2026").rglob("*.pdf"))), 1)
        # Modifier la dépense sans changer le fichier : rien de plus
        depense = Depense.objects.first()
        self.client.post(f"/app/depenses/{depense.pk}/modifier/", {
            "immeuble": self.immeuble.pk, "libelle": "Facture EDF novembre", "montant": "87.30",
            "date": "2026-11-27", "cle_repartition": self.cle.pk})
        self.assertEqual(len(list((self.dossier / "2026").rglob("*.pdf"))), 1)

    def test_charge_et_saisie_rapide(self):
        self.client.post(f"/app/immeubles/{self.immeuble.pk}/charges-fiscales/creer/", {
            "immeuble": self.immeuble.pk, "type_charge": "TAXE_FONCIERE", "date_facture": "2025-09-01",
            "montant": "1200", "libelle": "Taxe fonciere 2025",
            "justificatif": SimpleUploadedFile("taxe.pdf", b"%PDF-1.4 taxe", content_type="application/pdf")})
        self.assertEqual((self.dossier / "2025" / "Impôts et taxes" / "2025-09-01 Taxe fonciere 2025 - 1200,00 €.pdf")
                         .read_bytes(), b"%PDF-1.4 taxe")

        # Saisie rapide « les deux » : un seul fichier, nommé avec le total de la facture
        reponse = self.client.post("/app/depenses/ajouter/", {
            "nature": "MIXTE", "type_charge": "TAXE_FONCIERE", "immeuble": self.immeuble.pk,
            "cle_repartition": self.cle.pk, "montant": "1300", "montant_a_repartir": "150",
            "libelle": "Taxe fonciere 2026", "date": "2026-10-15",
            "justificatif": SimpleUploadedFile("taxe26.pdf", b"%PDF-1.4 taxe 2026", content_type="application/pdf")})
        self.assertEqual(reponse.status_code, 302)
        fichiers = [p.name for p in (self.dossier / "2026").rglob("*.pdf")]
        self.assertEqual(fichiers, ["2026-10-15 Taxe fonciere 2026 - 1300,00 €.pdf"])

    def test_bien_sans_dossier_ou_archives_en_panne(self):
        self.immeuble.dossier_archives = ""
        self.immeuble.save()
        self.assertEqual(self.nouvelle_depense("f.pdf", b"%PDF-1.4 un").status_code, 204)
        self.assertFalse((self.dossier / "2026").exists())

        # Dossier d'archives disparu : la dépense est enregistrée, un avertissement est affiché
        self.immeuble.dossier_archives = "Residence A/Disparu"
        self.immeuble.save()
        self.assertEqual(self.nouvelle_depense("g.pdf", b"%PDF-1.4 deux").status_code, 204)
        self.assertEqual(Depense.objects.count(), 2)
        self.assertContains(self.client.get("/app/"), "pas copié dans les archives du bien")

    def test_commande_pour_les_anciens_justificatifs(self):
        from django.core.files.base import ContentFile
        depense = Depense(immeuble=self.immeuble, cle_repartition=self.cle, date=date(2026, 3, 2),
                          libelle="Plombier fuite", montant=Decimal("140"))
        depense.justificatif.save("plombier.pdf", ContentFile(b"%PDF-1.4 plombier"), save=False)
        depense.save()
        # Charge qui partage le fichier de la dépense : comptée une seule fois
        ChargeFiscale.objects.create(immeuble=self.immeuble, type_charge="TRAVAUX", annee=2026,
                                     montant=Decimal("40"), justificatif=depense.justificatif.name)
        # Déjà dans les archives (classée par Claude) : rien à faire
        deja = Depense(immeuble=self.immeuble, date=date(2026, 1, 5), libelle="EDF", montant=Decimal("10"))
        deja.justificatif.save("edf.pdf", ContentFile(b"%PDF-1.4 existant"), save=False)
        deja.save()

        def lancer(*options):
            sortie = io.StringIO()
            call_command("archiver_justificatifs", *options, stdout=sortie)
            return sortie.getvalue()

        texte = lancer()
        self.assertIn("APERÇU SEULEMENT", texte)
        self.assertIn("À copier dans les archives : 1", texte)
        self.assertIn("Residence A/Factures/2026/Travaux et entretien/2026-03-02 Plombier fuite - 140,00 €.pdf", texte)
        self.assertIn("Déjà dans les archives (rien à faire) : 1", texte)
        self.assertFalse((self.dossier / "2026").exists())

        self.assertIn("✅ 1 justificatif(s) copié(s)", lancer("--apply"))
        self.assertEqual((self.dossier / "2026" / "Travaux et entretien" / "2026-03-02 Plombier fuite - 140,00 €.pdf")
                         .read_bytes(), b"%PDF-1.4 plombier")
        self.assertIn("Rien à copier.", lancer("--apply"))
        self.assertEqual((self.dossier / "edf.pdf").read_bytes(), b"%PDF-1.4 existant")


# --------------------------------------------------------------------------- recalage de crédit

class RecalageCreditTests(ConnecteFixture):
    """Recalage d'un crédit sur les chiffres réels de la banque, mensualité imposée,
    intérêts réels de l'année (attestation fiscale). Calculs faits à la main en
    commentaire ; contrôle indépendant : tests_controle.RecalageCreditControleTests."""

    def creer_credit(self, **champs):
        valeurs = dict(immeuble=self.immeuble, nom_banque="Banque A", type_credit='AMORTISSABLE')
        valeurs.update(champs)
        credit = CreditImmobilier.objects.create(**valeurs)
        CreditGenerator(credit).creer_echeances_en_base()
        return credit

    def credit_1(self):
        return self.creer_credit(capital_emprunte=Decimal("174200"), taux_interet=Decimal("1.65"), duree_mois=216,
                                 date_debut=date(2016, 5, 10), assurance_mensuelle=Decimal("31.94"))

    def credit_2(self):
        return self.creer_credit(capital_emprunte=Decimal("131043"), taux_interet=Decimal("2.20"), duree_mois=216,
                                 date_debut=date(2014, 11, 5), mensualite_imposee=Decimal("735.26"))

    def credit_court(self, **champs):
        # 12 000 € à 1,20 % sur 12 mois, 1re échéance le 01/02/2025 : intérêts = restant dû x 0,001
        return self.creer_credit(capital_emprunte=Decimal("12000"), taux_interet=Decimal("1.20"), duree_mois=12,
                                 date_debut=date(2025, 1, 1), **champs)

    def echeance(self, credit, jour):
        return credit.echeances.get(date_echeance=jour)

    def ajouter_recalage(self, credit, jour, reel, mensualite='', source="Site de la banque"):
        return self.client.post(f'/app/credits/{credit.pk}/recalages/creer/', {
            'date': jour, 'capital_restant_du_reel': reel, 'mensualite_hors_assurance': mensualite,
            'source': source})

    # ----------------------------------------------------------- sans recalage : rien ne change

    def test_sans_recalage_rien_ne_change(self):
        """Mensualité = 174 200 x t / (1 - (1 + t)^-216), t = 1,65 % / 12 = 0,001375 -> 932,71 €.
        Intérêts d'une échéance = restant dû précédent x 1,65 / 1200, arrondi au centime ;
        capital = 932,71 - intérêts. Restant dû au 10/12/2024 (échéance n° 103) : 97 555,20 €.
          10/01/2025 : 97 555,20 x 0,001375 = 134,14 ; capital 798,57 -> 96 756,63
          10/02/2025 : 96 756,63 x 0,001375 = 133,04 ; capital 799,67 -> 95 956,96
          ... (même règle chaque mois) : 131,94 ; 130,84 ; 129,74 ; 128,63 ; 127,53 ; 126,42 ;
          125,31 ; 124,20 ; 123,09 ; 121,98
          Total 2025 = 134,14 + 133,04 + 131,94 + 130,84 + 129,74 + 128,63 + 127,53 + 126,42
                     + 125,31 + 124,20 + 123,09 + 121,98 = 1 536,86 €
          10/11/2026 : restant 79 730,66 x 0,001375 = 109,63 ; capital 932,71 - 109,63 = 823,08
                       -> 79 730,66 - 823,08 = 78 907,58 €
        """
        credit = self.credit_1()
        self.assertEqual(credit.mensualite_calculee, Decimal("932.71"))
        self.assertEqual(credit.mensualite_hors_assurance, Decimal("932.71"))
        self.assertEqual(credit.echeances.count(), 216)
        self.assertEqual(credit.date_fin, date(2034, 5, 10))
        self.assertEqual(RentabiliteCalculator.get_interets_annuels(self.immeuble, 2025), Decimal("1536.86"))
        self.assertEqual(self.echeance(credit, date(2026, 11, 10)).capital_restant_du, Decimal("78907.58"))
        janvier = self.echeance(credit, date(2025, 1, 10))
        self.assertEqual((janvier.interets, janvier.capital_rembourse), (Decimal("134.14"), Decimal("798.57")))
        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2025)
        self.assertEqual(bilan['charges']['interets_emprunts'], Decimal("1536.86"))
        self.assertEqual(bilan['charges']['source_interets'], 'echeancier')

    # ----------------------------------------------------------- recalages

    def test_recalage_avec_mensualite(self):
        """Recalage au 10/11/2026 : restant dû réel 78 889,17 €, mensualité 932,71 €.
        Ligne du 10/11/2026 : calcul normal (restant calculé 78 907,58), remplacé par 78 889,17 :
          écart = 78 889,17 - 78 907,58 = -18,41 €.
        10/12/2026 : intérêts = 78 889,17 x 1,65 / 1200 = 108,4726 -> 108,47 €
                     capital  = 932,71 - 108,47 = 824,24 €
                     restant  = 78 889,17 - 824,24 = 78 064,93 €
        """
        credit = self.credit_1()
        credit.echeances.filter(numero_echeance__lte=5).update(payee=True, date_paiement=date(2016, 10, 10))
        r = self.ajouter_recalage(credit, '2026-11-10', '78889.17', '932.71')
        self.assertEqual(r.status_code, 204, r.content)

        self.assertEqual(self.echeance(credit, date(2026, 11, 10)).capital_restant_du, Decimal("78889.17"))
        decembre = self.echeance(credit, date(2026, 12, 10))
        self.assertEqual(decembre.interets, Decimal("108.47"))
        self.assertEqual(decembre.capital_rembourse, Decimal("824.24"))
        self.assertEqual(decembre.capital_restant_du, Decimal("78064.93"))
        # Les échéances payées restent cochées, la fin du crédit vient de l'échéancier
        self.assertEqual(credit.echeances.filter(payee=True).count(), 5)
        derniere = credit.echeances.order_by('-numero_echeance').first()
        self.assertEqual(derniere.capital_restant_du, Decimal("0.00"))
        self.assertEqual(credit.date_fin, derniere.date_echeance)
        self.assertEqual(credit.mensualite_et_origine(date(2026, 12, 1)), (Decimal("932.71"), "recalage du 10/11/2026"))
        # Avant le recalage : l'échéancier d'origine est inchangé
        self.assertEqual(self.echeance(credit, date(2025, 1, 10)).interets, Decimal("134.14"))
        self.assertEqual(RentabiliteCalculator.get_interets_annuels(self.immeuble, 2025), Decimal("1536.86"))
        # Page du crédit : recalage, écart, ligne marquée
        page = self.client.get(f'/app/credits/{credit.pk}/')
        self.assertContains(page, "78\u00a0889,17 €")
        self.assertContains(page, "-18,41 €")
        self.assertContains(page, ">recalage</span>")

    def test_recalage_avec_mensualite_imposee(self):
        """Mensualité imposée 735,26 € ; recalage au 05/12/2026 : restant dû réel 49 103,30 € (sans
        mensualité : la mensualité imposée continue).
        05/01/2027 : intérêts = 49 103,30 x 2,20 / 1200 = 90,0227 -> 90,02 €
                     capital  = 735,26 - 90,02 = 645,24 €
                     restant  = 49 103,30 - 645,24 = 48 458,06 €
        Restant dû calculé au 05/12/2026 : 48 906,59 -> écart = 49 103,30 - 48 906,59 = +196,71 €.
        Le restant dû étant plus élevé que prévu, le crédit finit un mois après la date du contrat.
        """
        credit = self.credit_2()
        self.assertEqual(self.echeance(credit, date(2026, 12, 5)).capital_restant_du, Decimal("48906.59"))
        self.assertEqual(self.ajouter_recalage(credit, '2026-12-05', '49103.30').status_code, 204)

        janvier = self.echeance(credit, date(2027, 1, 5))
        self.assertEqual(janvier.interets, Decimal("90.02"))
        self.assertEqual(janvier.capital_rembourse, Decimal("645.24"))
        self.assertEqual(janvier.capital_restant_du, Decimal("48458.06"))
        recalage = credit.recalages.get()
        ligne = next(e for e in CreditGenerator(credit).generer_echeancier() if e['date_echeance'] == recalage.date)
        self.assertEqual(ligne['recalage']['ecart'], Decimal("196.71"))
        self.assertEqual(credit.date_fin_prevue, date(2032, 11, 5))
        self.assertEqual(credit.date_fin, date(2032, 12, 5))
        self.assertEqual(credit.mensualite_et_origine(date(2027, 1, 1)),
                         (Decimal("735.26"), "imposée (chiffre de la banque)"))

    def test_mensualite_imposee_des_la_premiere_echeance(self):
        """Mensualité calculée 1 006,51 € ; imposée 1 000,50 € :
        01/02/2025 : intérêts = 12 000 x 0,001 = 12,00 ; capital = 1 000,50 - 12,00 = 988,50 -> 11 011,50.
        Sans recalage, la 12e échéance (01/01/2026) solde le capital (1 071,96 €)."""
        credit = self.credit_court(mensualite_imposee=Decimal("1000.50"))
        self.assertEqual(credit.mensualite_calculee, Decimal("1006.51"))
        premiere = credit.echeances.get(numero_echeance=1)
        self.assertEqual((premiere.interets, premiere.capital_rembourse, premiere.capital_restant_du),
                         (Decimal("12.00"), Decimal("988.50"), Decimal("11011.50")))
        derniere = credit.echeances.get(numero_echeance=12)
        self.assertEqual((derniere.capital_rembourse, derniere.capital_restant_du), (Decimal("1071.96"), Decimal("0")))
        self.assertEqual(credit.echeances.count(), 12)
        self.assertEqual(credit.mensualite, Decimal("1000.50"))
        # Interdite sur un crédit in fine, et doit être positive
        # (1er mois : 12 000 x 0,001 = 12,00 € d'intérêts : 12 € ne rembourserait rien)
        for type_credit, montant in (('IN_FINE', Decimal("100")), ('AMORTISSABLE', Decimal("0")),
                                     ('AMORTISSABLE', Decimal("12"))):
            credit.type_credit, credit.mensualite_imposee = type_credit, montant
            with self.assertRaises(ValidationError):
                credit.full_clean()

    def test_plusieurs_recalages_et_fin_anticipee(self):
        """Crédit de 12 000 € à 1,20 % (intérêts = restant dû x 0,001), 1re échéance 01/02/2025.
        Recalage 1 au 01/03/2025 : restant 9 500 €, mensualité 2 000 €.
        Recalage 2 au 01/05/2025 : restant 6 000 €, sans mensualité (2 000 € continue).
          01/04 : intérêts 9,50 ; capital 1 990,50 -> 7 509,50
          01/05 : intérêts 7,5095 -> 7,51 ; capital 1 992,49 -> 5 517,01 calculé, remplacé par 6 000
                  (écart +482,99)
          01/06 : intérêts 6,00 ; capital 1 994,00 -> 4 006,00
          01/07 : intérêts 4,006 -> 4,01 ; capital 1 995,99 -> 2 010,01
          01/08 : intérêts 2,01001 -> 2,01 ; capital 1 997,99 -> 12,02
          01/09 : intérêts 0,01202 -> 0,01 ; capital 12,02 (dernière échéance ajustée) -> 0
        Fin le 01/09/2025 au lieu du 01/01/2026.
        Sans le recalage 2 : ... 01/07 -> 1 526,05 ; 01/08 : intérêts 1,53, capital 1 526,05 -> 0.
        """
        credit = self.credit_court()
        self.assertEqual(self.ajouter_recalage(credit, '2025-03-01', '9500', '2000').status_code, 204)
        self.assertEqual(self.ajouter_recalage(credit, '2025-05-01', '6000').status_code, 204)
        lignes = [(e.date_echeance, e.interets, e.capital_rembourse, e.capital_restant_du)
                  for e in credit.echeances.filter(date_echeance__gte=date(2025, 4, 1)).order_by('numero_echeance')]
        self.assertEqual(lignes, [
            (date(2025, 4, 1), Decimal("9.50"), Decimal("1990.50"), Decimal("7509.50")),
            (date(2025, 5, 1), Decimal("7.51"), Decimal("1992.49"), Decimal("6000.00")),
            (date(2025, 6, 1), Decimal("6.00"), Decimal("1994.00"), Decimal("4006.00")),
            (date(2025, 7, 1), Decimal("4.01"), Decimal("1995.99"), Decimal("2010.01")),
            (date(2025, 8, 1), Decimal("2.01"), Decimal("1997.99"), Decimal("12.02")),
            (date(2025, 9, 1), Decimal("0.01"), Decimal("12.02"), Decimal("0.00")),
        ])
        self.assertEqual(credit.date_fin, date(2025, 9, 1))
        self.assertEqual(credit.mensualite_en_vigueur(date(2025, 6, 15)), Decimal("2000"))
        self.assertEqual(credit.mensualite_en_vigueur(date(2025, 2, 15)), Decimal("1006.51"))
        page = self.client.get(f'/app/credits/{credit.pk}/')
        self.assertContains(page, "482,99 €")
        self.assertContains(page, "fin prévue au contrat : 01/01/2026")

        # Suppression du recalage 2 : échéancier recalculé sans lui
        second = credit.recalages.get(date=date(2025, 5, 1))
        r = self.client.post(f'/app/recalages/{second.pk}/supprimer/')
        self.assertEqual(r.status_code, 204)
        self.assertFalse(RecalageCredit.objects.filter(pk=second.pk).exists())
        derniere = credit.echeances.order_by('-numero_echeance').first()
        self.assertEqual((derniere.date_echeance, derniere.interets, derniere.capital_rembourse),
                         (date(2025, 8, 1), Decimal("1.53"), Decimal("1526.05")))

        # Modification du recalage 1 (restant dû) : recalcul
        premier = credit.recalages.get()
        r = self.client.post(f'/app/recalages/{premier.pk}/modifier/', {
            'date': '2025-03-01', 'capital_restant_du_reel': '9000', 'mensualite_hors_assurance': '2000',
            'source': ''})
        self.assertEqual(r.status_code, 204, r.content)
        # 01/04 : intérêts 9 000 x 0,001 = 9,00 ; capital 1 991,00 -> 7 009,00
        self.assertEqual(self.echeance(credit, date(2025, 4, 1)).capital_restant_du, Decimal("7009.00"))

    def test_recalages_refuses(self):
        credit = self.credit_court()
        credit.echeances.filter(numero_echeance=1).update(payee=True)
        avant = list(credit.echeances.values_list('pk', flat=True))
        cas = (
            # 15/03/2025 : entre le 01/03 (14 jours) et le 01/04 (17 jours)
            (('2025-03-15', '9500'), "n'est pas une date d'échéance du crédit (échéance la plus proche : 01/03/2025)"),
            (('2026-03-01', '100'), "tombe après la dernière échéance du crédit (01/01/2026)"),
            # 9 500 x 0,001 = 9,50 € d'intérêts > 5 € de mensualité
            (('2025-03-01', '9500', '5'), "ne couvre pas les intérêts"),
            (('2025-03-01', '12000.01'), "Plus que le capital emprunté"),
            (('2025-03-01', '-1'), "ne peut pas être négatif"),
        )
        from django.utils.html import escape
        for arguments, message in cas:
            r = self.ajouter_recalage(credit, *arguments)
            self.assertEqual(r.status_code, 200, arguments)
            self.assertContains(r, escape(message))
        self.assertFalse(credit.recalages.exists())
        self.assertEqual(list(credit.echeances.values_list('pk', flat=True)), avant)  # rien recalculé
        # Deux recalages à la même date
        self.assertEqual(self.ajouter_recalage(credit, '2025-03-01', '9500').status_code, 204)
        self.assertContains(self.ajouter_recalage(credit, '2025-03-01', '9400'), "même date")
        # Crédit in fine : pas de recalage
        in_fine = self.creer_credit(capital_emprunte=Decimal("50000"), taux_interet=Decimal("2"), duree_mois=60,
                                    date_debut=date(2024, 1, 1), type_credit='IN_FINE')
        self.assertContains(self.ajouter_recalage(in_fine, '2024-03-01', '50000'), "crédits amortissables")
        self.assertNotContains(self.client.get(f'/app/credits/{in_fine.pk}/'), "Ajouter un recalage")

    def test_suppression_impossible_et_conditions_du_credit(self):
        """Recalage A au 01/03/2025 (mensualité 100 €, le crédit s'allonge), recalage B au 01/06/2026,
        après la fin prévue (01/01/2026) : sans A, B tomberait après la fin -> A ne se supprime pas."""
        credit = self.credit_court()
        self.assertEqual(self.ajouter_recalage(credit, '2025-03-01', '9500', '100').status_code, 204)
        self.assertEqual(self.ajouter_recalage(credit, '2026-06-01', '8000').status_code, 204)
        premier = credit.recalages.get(date=date(2025, 3, 1))
        self.assertContains(self.client.get(f'/app/recalages/{premier.pk}/supprimer/'), "Impossible de supprimer")
        self.client.post(f'/app/recalages/{premier.pk}/supprimer/')
        self.assertTrue(RecalageCredit.objects.filter(pk=premier.pk).exists())

        # Modifier la date de début du crédit : les recalages ne tombent plus sur des échéances -> refusé
        donnees = {'immeuble': self.immeuble.pk, 'nom_banque': 'Banque A', 'numero_pret': '',
                   'capital_emprunte': '12000', 'taux_interet': '1.20', 'duree_mois': '12',
                   'date_debut': '2025-01-15', 'type_credit': 'AMORTISSABLE', 'assurance_mensuelle': '0',
                   'mensualite_imposee': ''}
        r = self.client.post(f'/app/credits/{credit.pk}/modifier/', donnees)
        self.assertContains(r, "les recalages du crédit ne tiennent plus")
        credit.refresh_from_db()
        self.assertEqual(credit.date_debut, date(2025, 1, 1))
        # Une modification compatible (assurance) passe et recalcule
        donnees.update(date_debut='2025-01-01', assurance_mensuelle='10')
        self.assertEqual(self.client.post(f'/app/credits/{credit.pk}/modifier/', donnees).status_code, 204)
        self.assertEqual(self.echeance(credit, date(2026, 6, 1)).capital_restant_du, Decimal("8000.00"))
        self.assertEqual(self.echeance(credit, date(2026, 6, 1)).assurance, Decimal("10.00"))

    # ----------------------------------------------------------- intérêts réels de l'année

    def test_interets_reels_dans_le_bilan_fiscal(self):
        """Intérêts calculés 2025 : 1 536,86 € ; attestation de la banque : 1 540,12 €.
        Bilan 2025 : intérêts = 1 540,12 € ; assurance inchangée = 12 x 31,94 = 383,28 €.
        Les autres années gardent le calcul."""
        credit = self.credit_1()
        r = self.client.post(f'/app/credits/{credit.pk}/interets-reels/creer/', {
            'annee': '2025', 'montant': '1540.12', 'source': 'Attestation fiscale'})
        self.assertEqual(r.status_code, 204, r.content)

        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2025)
        self.assertEqual(bilan['charges']['interets_emprunts'], Decimal("1540.12"))
        self.assertEqual(bilan['charges']['source_interets'], 'attestation')
        self.assertEqual(bilan['charges']['assurance_emprunt'], Decimal("383.28"))
        self.assertEqual(RentabiliteCalculator.get_interets_annuels(self.immeuble, 2025), Decimal("1540.12"))
        bilan_2024 = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2024)
        self.assertEqual(bilan_2024['charges']['source_interets'], 'echeancier')

        page = self.client.get(f'/app/immeubles/{self.immeuble.pk}/fiscal/?annee=2025')
        self.assertContains(page, "1\u00a0540,12 €")
        self.assertContains(page, "attestation (calculé : 1\u00a0536,86 €)")
        self.assertContains(page, "1\u00a0923,40 €")  # total intérêts + assurance : 1 540,12 + 383,28
        page_credit = self.client.get(f'/app/credits/{credit.pk}/')
        self.assertContains(page_credit, "3,26 €")  # écart 1 540,12 - 1 536,86

        # Une seule fiche par année ; suppression : retour au calcul
        r = self.client.post(f'/app/credits/{credit.pk}/interets-reels/creer/', {'annee': '2025', 'montant': '1'})
        self.assertEqual(r.status_code, 200)
        reel = credit.interets_reels.get()
        self.assertEqual(self.client.post(f'/app/interets-reels/{reel.pk}/supprimer/').status_code, 204)
        bilan = FiscaliteCalculator.generer_bilan_fiscal(self.immeuble, 2025)
        self.assertEqual(bilan['charges']['interets_emprunts'], Decimal("1536.86"))


class RecalageCreditMcpTests(McpFixture):
    """Le connecteur Claude connaît recalage_credit, interets_reels_credit et la mensualité imposée."""

    def setUp(self):
        super().setUp()
        self.jeton = self.connecter()["access_token"]
        self.credit = CreditImmobilier.objects.create(
            immeuble=self.immeuble, nom_banque="Banque A", capital_emprunte=Decimal("174200"),
            taux_interet=Decimal("1.65"), duree_mois=216, date_debut=date(2016, 5, 10),
            assurance_mensuelle=Decimal("31.94"))
        CreditGenerator(self.credit).creer_echeances_en_base()

    def test_decrire_et_mensualite_imposee(self):
        erreur, types = self.outil(self.jeton, "decrire_donnees")
        self.assertFalse(erreur, types)
        self.assertTrue({"recalage_credit", "interets_reels_credit"} <= {t["type"] for t in types["types"]})
        erreur, credit = self.outil(self.jeton, "decrire_donnees", type="credit")
        self.assertIn("mensualite_imposee", {c["nom"] for c in credit["champs"]})

        erreur, resultat = self.outil(self.jeton, "enregistrer_objet", type="credit", id=self.credit.pk,
                                      valeurs={"mensualite_imposee": 940})
        self.assertFalse(erreur, resultat)
        self.assertIn("Échéancier recalculé", resultat["remarque"])
        self.assertEqual(resultat["fiche"]["mensualite_en_vigueur_hors_assurance"], "940.00")
        self.assertEqual(resultat["fiche"]["mensualite_calculee"], "932.71")
        # 1re échéance : intérêts 174 200 x 0,001375 = 239,525 -> 239,53 ; capital 940 - 239,53 = 700,47
        premiere = self.credit.echeances.get(numero_echeance=1)
        self.assertEqual(premiere.capital_rembourse, Decimal("700.47"))

    def test_recalage_echeances_et_suppression(self):
        erreur, resultat = self.outil(self.jeton, "enregistrer_objet", type="recalage_credit", valeurs={
            "credit": self.credit.pk, "date": "2026-11-10", "capital_restant_du_reel": 78889.17,
            "mensualite_hors_assurance": 932.71, "source": "Site de la banque"})
        self.assertFalse(erreur, resultat)
        self.assertIn("Échéancier du crédit recalculé", resultat["remarque"])
        self.assertEqual(resultat["fiche"]["ecart"], "-18.41")
        recalage_id = resultat["fiche"]["id"]

        # Échéance du 10/12/2026 : intérêts et capital amorti (108,47 + 824,24), restant 78 064,93
        erreur, liste = self.outil(self.jeton, "lister_objets", type="echeance_credit",
                                   filtres={"credit": self.credit.pk, "date_echeance": "2026-12-10"})
        self.assertFalse(erreur, liste)
        echeance = liste["fiches"][0]
        self.assertEqual((echeance["interets"], echeance["capital_rembourse"], echeance["capital_restant_du"]),
                         ("108.47", "824.24", "78064.93"))

        # Date qui n'est pas une échéance : refusé, rien n'est enregistré
        erreur, message = self.outil(self.jeton, "enregistrer_objet", type="recalage_credit", valeurs={
            "credit": self.credit.pk, "date": "2026-12-01", "capital_restant_du_reel": 78000})
        self.assertTrue(erreur)
        self.assertIn("échéance la plus proche : 10/12/2026", message)

        # Suppression en deux temps, puis échéancier d'origine
        erreur, apercu = self.outil(self.jeton, "supprimer_objet", type="recalage_credit", id=recalage_id)
        self.assertFalse(apercu["supprime"])
        erreur, fait = self.outil(self.jeton, "supprimer_objet", type="recalage_credit", id=recalage_id,
                                  confirmer=True)
        self.assertFalse(erreur, fait)
        self.assertTrue(fait["supprime"])
        self.assertIn("recalculé", fait["remarque"])
        # Sans recalage, 10/12/2026 : intérêts = 78 907,58 x 0,001375 = 108,4979 -> 108,50 ;
        # capital = 932,71 - 108,50 = 824,21 ; restant = 78 907,58 - 824,21 = 78 083,37
        decembre = self.credit.echeances.get(date_echeance=date(2026, 12, 10))
        self.assertEqual((decembre.interets, decembre.capital_restant_du), (Decimal("108.50"), Decimal("78083.37")))
        self.assertFalse(RecalageCredit.objects.exists())

    def test_interets_reels(self):
        erreur, resultat = self.outil(self.jeton, "enregistrer_objet", type="interets_reels_credit", valeurs={
            "credit": self.credit.pk, "annee": 2025, "montant": 1540.12, "source": "Attestation fiscale"})
        self.assertFalse(erreur, resultat)
        erreur, finances = self.outil(self.jeton, "lire_finances", immeuble_id=self.immeuble.pk, annee=2025)
        self.assertFalse(erreur, finances)
        self.assertEqual(finances["bilan_fiscal"]["interets_emprunts"], "1540.12")
        self.assertEqual(finances["bilan_fiscal"]["source_interets"], "attestation")
