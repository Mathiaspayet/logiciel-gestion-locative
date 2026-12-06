"""
Contrôle indépendant des calculs d'argent.

Chaque calcul de l'application est refait ici d'une autre façon, volontairement
naïve : jour par jour, avec des fractions exactes (pas d'arrondi intermédiaire),
puis comparé à l'application sur des situations tirées au hasard (baux mensuels
et trimestriels, entrées et sorties en cours de période, révisions en cours de
période, dépenses avec ou sans période, TVA, compteurs d'eau, crédits...).

S'y ajoutent des règles qui doivent TOUJOURS être vraies, quelle que soit la
situation (ex. : les parts de tous les locaux font le total des factures ; les
provisions d'une année sont exactement la somme des quittances de l'année).

Le tirage est reproductible (graine fixe). Pour un contrôle plus poussé :
    CONTROLE_ITERATIONS=2000 python manage.py test core.tests_controle
"""
import datetime
import os
import random
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from dateutil.relativedelta import relativedelta
from django.test import TestCase

from core import eau
from core.calculators import BailCalculator
from core.models import (
    Bail, BailTarification, ChargeFiscale, CleRepartition, Consommation, CreditImmobilier, Depense, Immeuble,
    InteretsReelsCredit, Local, Occupant, Proprietaire, QuotePart, RecalageCredit, ReleveCopropriete,
)
from core.patrimoine_calculators import (
    CreditGenerator, ErreurEcheancier, FiscaliteCalculator, RentabiliteCalculator,
)

ITERATIONS = int(os.environ.get('CONTROLE_ITERATIONS', '40'))
GRAINE = int(os.environ.get('CONTROLE_GRAINE', '20261202'))
UN_JOUR = datetime.timedelta(days=1)
D = Decimal


# --------------------------------------------------------------------------- outils du contrôleur

def jours(debut, fin):
    """Ensemble des jours de debut à fin, bornes comprises."""
    if debut > fin:
        return set()
    return {debut + datetime.timedelta(days=i) for i in range((fin - debut).days + 1)}


def fraction(valeur):
    return Fraction(str(valeur))


def centimes(valeur):
    """Arrondi au centime, demi-centime vers le haut (en valeur absolue), depuis une fraction exacte."""
    signe = -1 if valeur < 0 else 1
    entier = (abs(valeur) * 100 + Fraction(1, 2)).__floor__()
    return D(signe * entier) / 100


def periode_de(bail, jour):
    """(premier jour, dernier jour) de la période de paiement qui contient « jour » : trouvés en
    avançant période par période depuis le mois d'entrée (pas de formule)."""
    pas = 3 if bail.frequence_paiement == 'TRIMESTRIEL' else 1
    debut = datetime.date(bail.date_debut.year, bail.date_debut.month, 1)
    while True:
        suivant = debut + relativedelta(months=pas)
        if debut <= jour < suivant:
            return debut, suivant - UN_JOUR
        if jour < debut:
            debut -= relativedelta(months=pas)
        else:
            debut = suivant


def tarif_du_jour(tarifs, jour):
    trouves = [t for t in tarifs if t.date_debut <= jour and (t.date_fin is None or t.date_fin >= jour)]
    assert len(trouves) <= 1, "tarifications qui se chevauchent"
    return trouves[0] if trouves else None


def du_par_periode(bail, jours_a_compter, champ):
    """{début de période: montant exact} en additionnant, jour par jour, le montant du tarif du
    jour divisé par le nombre de jours de sa période de paiement."""
    tarifs = list(bail.tarifications.all())
    totaux = {}
    for jour in sorted(jours_a_compter):
        tarif = tarif_du_jour(tarifs, jour)
        if tarif is None:
            continue
        debut, fin = periode_de(bail, jour)
        totaux[debut] = totaux.get(debut, Fraction(0)) + fraction(getattr(tarif, champ)) / ((fin - debut).days + 1)
    return totaux


def presence(bail, debut, fin):
    return jours(max(debut, bail.date_debut), min(fin, bail.date_fin) if bail.date_fin else fin)


# --------------------------------------------------------------------------- situations au hasard

class Hasard:
    def __init__(self, graine):
        self.r = random.Random(graine)

    def montant(self, mini, maxi):
        return D(self.r.randint(mini * 100, maxi * 100)) / 100

    def jour(self, debut, fin):
        return debut + datetime.timedelta(days=self.r.randint(0, (fin - debut).days))

    def choix(self, *valeurs):
        return self.r.choice(valeurs)


def creer_immeuble(nombre_locaux):
    proprietaire = Proprietaire.objects.create(nom="P", adresse="1 rue A", ville="V", code_postal="00000")
    immeuble = Immeuble.objects.create(proprietaire=proprietaire, nom="Immeuble", adresse="1 rue A", ville="V",
                                       code_postal="00000", prix_achat=D("200000"),
                                       date_achat=datetime.date(2015, 1, 1))
    locaux = [Local.objects.create(immeuble=immeuble, numero_porte=str(i + 1), surface_m2=D("40"))
              for i in range(nombre_locaux)]
    return immeuble, locaux


def creer_bail(h, local, debut, fin=None, tva=None):
    bail = Bail.objects.create(
        local=local, date_debut=debut, date_fin=fin,
        frequence_paiement=h.choix('MENSUEL', 'TRIMESTRIEL'),
        soumis_tva=h.choix(True, False, False) if tva is None else tva,
        taux_tva=h.choix(D("20"), D("20"), D("10"), D("5.5")), depot_garantie=h.montant(0, 2000))
    Occupant.objects.create(bail=bail, nom="Nom", prenom="Prenom", role='LOCATAIRE')
    # 1 à 3 tarifications qui se suivent sans trou, changements à des dates quelconques
    limite = fin or datetime.date(2027, 12, 31)
    bornes = [debut]
    if (limite - debut).days > 5:
        for coupure in sorted(h.jour(debut + datetime.timedelta(days=2), limite) for _ in range(h.r.randint(0, 2))):
            # Une tarification dure au moins deux jours (règle de l'application)
            if (coupure - bornes[-1]).days >= 2:
                bornes.append(coupure)
    for i, depart in enumerate(bornes):
        arrivee = bornes[i + 1] - UN_JOUR if i + 1 < len(bornes) else None
        BailTarification.objects.create(bail=bail, date_debut=depart, date_fin=arrivee,
                                        loyer_hc=h.montant(300, 4000), charges=h.montant(0, 400),
                                        taxes=h.choix(D("0"), h.montant(0, 300)))
    bail = Bail.objects.get(pk=bail.pk)
    # Aucun trou : chaque jour du bail a un tarif
    tarifs = list(bail.tarifications.all())
    assert all(tarif_du_jour(tarifs, borne) for borne in bornes)
    return bail


class ControleFixture(TestCase):
    def setUp(self):
        self.h = Hasard(GRAINE)


# --------------------------------------------------------------------------- quittances et provisions

class QuittancesEtProvisionsTests(ControleFixture):

    def test_quittances_contre_le_calcul_jour_par_jour(self):
        """Chaque quittance = somme, jour dû par jour dû, du tarif du jour / jours de la période."""
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            debut = h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 6, 30))
            fin = h.choix(None, h.jour(debut + datetime.timedelta(days=20), datetime.date(2026, 12, 31)))
            bail = creer_bail(h, locaux[0], debut, fin)
            jour = h.jour(debut, fin or datetime.date(2026, 12, 31))
            p_debut, p_fin = periode_de(bail, jour)
            self.assertEqual(BailCalculator.debut_periode_paiement(bail, jour), p_debut)
            dus = presence(bail, p_debut, p_fin)
            attendu = {champ: centimes(sum(du_par_periode(bail, dus, champ).values(), Fraction(0)))
                       for champ in ('loyer_hc', 'charges', 'taxes')}
            m = BailCalculator.calculer_montants_periode(bail, p_debut)
            contexte = f"bail {bail.frequence_paiement} du {bail.date_debut} au {bail.date_fin}, période {p_debut}"
            for champ in attendu:
                self.assertEqual(m[champ], attendu[champ], f"{champ} : {contexte}")
            tva = centimes((fraction(attendu['loyer_hc']) + fraction(attendu['charges']))
                           * fraction(bail.taux_tva) / 100) if bail.soumis_tva else D("0")
            self.assertEqual(m['montant_tva'], tva, contexte)
            self.assertEqual(m['total'], attendu['loyer_hc'] + attendu['charges'] + attendu['taxes'] + tva, contexte)
            self.assertEqual(m['nb_jours_dus'], len(dus), contexte)
            bail.delete()

    def test_provisions_d_une_annee_egales_aux_quittances(self):
        """Les provisions déduites dans la régularisation d'une année sont, au centime près, ce que
        les quittances ont demandé : somme des quittances des périodes entières de l'année, plus la
        part au prorata des jours pour une période à cheval sur deux années."""
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            debut = h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 10, 31))
            fin = h.choix(None, None, h.jour(debut + datetime.timedelta(days=20), datetime.date(2026, 12, 31)))
            bail = creer_bail(h, locaux[0], debut, fin)
            annee = h.choix(2024, 2025, 2026)
            a_debut, a_fin = datetime.date(annee, 1, 1), datetime.date(annee, 12, 31)
            contexte = f"bail {bail.frequence_paiement} du {bail.date_debut} au {bail.date_fin}, année {annee}"
            for champ in ('charges', 'taxes'):
                exact = du_par_periode(bail, presence(bail, a_debut, a_fin), champ)
                attendu = sum((centimes(v) for v in exact.values()), D("0"))
                total, _details = BailCalculator.calculer_provisions_mensuelles(bail, a_debut, a_fin, champ=champ)
                self.assertEqual(total, attendu, f"{champ} : {contexte}")
                # Périodes entièrement dans l'année : exactement le montant de la quittance
                for p_debut in exact:
                    p_fin = periode_de(bail, p_debut)[1]
                    if a_debut <= p_debut and p_fin <= a_fin:
                        quittance = BailCalculator.calculer_montants_periode(bail, p_debut)[champ]
                        self.assertEqual(centimes(exact[p_debut]), quittance, f"{champ} {p_debut} : {contexte}")
            bail.delete()

    def test_les_deux_semestres_font_l_annee(self):
        """Provisions du 1er semestre + du 2nd = provisions de l'année (au centime par période coupée)."""
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            bail = creer_bail(h, locaux[0], h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 3, 1)))
            annee, s1, s2 = (BailCalculator.calculer_provisions_mensuelles(bail, a, b)[0] for a, b in (
                (datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                (datetime.date(2025, 1, 1), datetime.date(2025, 6, 30)),
                (datetime.date(2025, 7, 1), datetime.date(2025, 12, 31))))
            self.assertLessEqual(abs(annee - (s1 + s2)), D("0.01"), f"{bail.frequence_paiement} {bail.date_debut}")
            bail.delete()

    def test_loyers_de_l_annee_egaux_aux_quittances(self):
        """Loyers annuels (bilan fiscal, rendement) = loyers des quittances de l'année."""
        h = self.h
        for _ in range(max(ITERATIONS // 4, 5)):
            immeuble, locaux = creer_immeuble(1)
            debut = h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 10, 31))
            fin = h.choix(None, h.jour(debut + datetime.timedelta(days=20), datetime.date(2026, 12, 31)))
            bail = creer_bail(h, locaux[0], debut, fin)
            annee = h.choix(2024, 2025, 2026)
            exact = du_par_periode(bail, presence(bail, datetime.date(annee, 1, 1), datetime.date(annee, 12, 31)),
                                   'loyer_hc')
            attendu = sum((centimes(v) for v in exact.values()), D("0"))
            immeuble = Immeuble.objects.get(pk=immeuble.pk)
            self.assertEqual(RentabiliteCalculator.get_loyers_annuels(immeuble, annee), attendu,
                             f"bail {bail.frequence_paiement} du {bail.date_debut} au {bail.date_fin}, {annee}")


# --------------------------------------------------------------------------- régularisation des charges

def regulariser(bail, debut, fin):
    from core.pdf_generator import PDFGenerator
    generateur = PDFGenerator(Bail.objects.get(pk=bail.pk))
    generateur.generer_regularisation(debut, fin, False)
    return generateur.resultat_regularisation


class RegularisationTests(ControleFixture):

    def situation(self, h, nombre_locaux=3, presence_complete=False, tva=None):
        immeuble, locaux = creer_immeuble(nombre_locaux)
        cles = []
        for nom in ("Generales", "Entretien"):
            cle = CleRepartition.objects.create(immeuble=immeuble, nom=nom)
            for local in locaux:
                if presence_complete or h.r.random() < 0.85:
                    QuotePart.objects.create(cle=cle, local=local, valeur=h.montant(1, 500))
            cles.append(cle)
        baux = []
        for local in locaux:
            if presence_complete:
                debut, fin = h.jour(datetime.date(2022, 1, 1), datetime.date(2024, 12, 31)), None
            else:
                debut = h.jour(datetime.date(2024, 1, 1), datetime.date(2025, 11, 30))
                fin = h.choix(None, h.jour(debut + datetime.timedelta(days=15), datetime.date(2026, 6, 30)))
            baux.append(creer_bail(h, local, debut, fin, tva=tva))
        depenses = []
        for i in range(h.r.randint(3, 8)):
            date_facture = h.jour(datetime.date(2024, 10, 1), datetime.date(2026, 3, 31))
            periode = {}
            if h.r.random() < 0.5:
                p_debut = h.jour(datetime.date(2024, 9, 1), datetime.date(2025, 12, 1))
                periode = {'date_debut': p_debut, 'date_fin': p_debut + datetime.timedelta(days=h.r.randint(0, 400))}
            montant = h.montant(10, 3000)
            est_taxe = h.r.random() < 0.2
            tva_facture = h.choix(None, D("0"), (montant / 6).quantize(D("0.01")))
            depenses.append(Depense.objects.create(
                immeuble=immeuble, cle_repartition=h.choix(cles[0], cles[0], cles[1], None), date=date_facture,
                libelle=f"Depense {i}", montant=montant, montant_tva=D("0") if est_taxe else tva_facture,
                est_une_taxe=est_taxe, **periode))
        return immeuble, locaux, cles, baux, depenses

    def attendu(self, bail, depenses, debut, fin):
        """Régularisation refaite jour par jour. Returns: dict comme resultat_regularisation."""
        periode, occupation = jours(debut, fin), presence(bail, debut, fin)
        local = bail.local
        reel = taxes = D("0")
        for depense in depenses:
            cle = depense.cle_repartition
            if cle is None:
                continue
            parts = {qp.local_id: fraction(qp.valeur) for qp in cle.quote_parts.all()}
            if local.pk not in parts or sum(parts.values()) == 0:
                continue
            base = fraction(depense.montant)
            if bail.soumis_tva:
                base -= fraction(depense.montant_tva or 0)
            part = base * parts[local.pk] / sum(parts.values())
            if depense.date_debut and depense.date_fin:
                couverts = jours(depense.date_debut, depense.date_fin)
                if not (couverts & periode) and not (debut <= depense.date <= fin):
                    continue
                part = part * len(couverts & periode & occupation) / len(couverts)
            else:
                if not (debut <= depense.date <= fin):
                    continue
                part = part * len(occupation) / len(periode)
            part = centimes(part)
            reel += part
            if depense.est_une_taxe:
                taxes += part
        provisions = {champ: sum((centimes(v) for v in du_par_periode(bail, occupation, champ).values()), D("0"))
                      for champ in ('charges', 'taxes')}
        if bail.soumis_tva:
            solde_charges = (reel - taxes) - provisions['charges']
            tva = centimes(fraction(solde_charges) * fraction(bail.taux_tva) / 100)
            solde = solde_charges + tva + (taxes - provisions['taxes'])
        else:
            tva = D("0")
            solde = reel - provisions['charges'] - provisions['taxes']
        return {'total_reel': reel, 'provisions_charges': provisions['charges'],
                'provisions_taxes': provisions['taxes'], 'tva': tva, 'solde': solde}

    def test_regularisation_contre_le_calcul_jour_par_jour(self):
        h = self.h
        for _ in range(max(ITERATIONS // 2, 5)):
            _immeuble, _locaux, _cles, baux, depenses = self.situation(h)
            debut, fin = h.choix(
                (datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                (datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                (datetime.date(2025, 7, 1), datetime.date(2026, 6, 30)),
                (datetime.date(2025, 3, 15), datetime.date(2025, 9, 20)))
            for bail in baux:
                if not presence(bail, debut, fin):
                    continue
                attendu = self.attendu(bail, depenses, debut, fin)
                obtenu = regulariser(bail, debut, fin)
                contexte = (f"bail {bail.frequence_paiement} tva={bail.soumis_tva} du {bail.date_debut} au "
                            f"{bail.date_fin}, régularisation {debut} - {fin}")
                for cle, valeur in attendu.items():
                    self.assertEqual(obtenu[cle], valeur, f"{cle} : {contexte}")

    def test_toutes_les_parts_font_le_total_des_factures(self):
        """Tous les locaux occupés toute l'année, toutes les factures datées dans l'année : la somme
        des parts des locataires est le total des factures réparties (au centime par part près)."""
        h = self.h
        debut, fin = datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)
        for _ in range(max(ITERATIONS // 4, 5)):
            _immeuble, locaux, _cles, baux, depenses = self.situation(h, presence_complete=True, tva=False)
            for depense in depenses:  # facture datée dans l'année, période ramenée dans l'année
                p_debut = max(depense.date_debut, debut) if depense.date_debut else None
                p_fin = min(depense.date_fin, fin) if depense.date_fin else None
                if p_debut and p_fin and p_debut > p_fin:
                    p_debut = p_fin = None
                Depense.objects.filter(pk=depense.pk).update(
                    date=datetime.date(2025, 6, 15), date_debut=p_debut, date_fin=p_fin)
            reparties = [d for d in Depense.objects.filter(pk__in=[d.pk for d in depenses])
                         if d.cle_repartition_id]
            total = sum((d.montant for d in reparties), D("0"))
            obtenu = sum((regulariser(bail, debut, fin)['total_reel'] for bail in baux), D("0"))
            marge = D("0.005") * len(reparties) * len(locaux)
            self.assertLessEqual(abs(obtenu - total), marge, f"{obtenu} contre {total}")

    def test_releves_au_prix_fixe_selon_la_presence(self):
        """Compteur au prix fixe (sans facture avec m³) : la consommation du relevé est comptée au
        prorata des jours du relevé qui tombent dans la régularisation ET dans la présence."""
        h = self.h
        immeuble, locaux = creer_immeuble(1)
        cle = CleRepartition.objects.create(immeuble=immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                            prix_unitaire=D("4.2157"))
        debut, fin = datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)
        for _ in range(max(ITERATIONS // 4, 5)):
            entree = h.jour(datetime.date(2024, 6, 1), datetime.date(2025, 9, 1))
            bail = creer_bail(h, locaux[0], entree, h.choix(None, h.jour(entree + datetime.timedelta(days=30),
                                                                         datetime.date(2026, 3, 1))), tva=False)
            Consommation.objects.all().delete()
            r_debut = h.jour(datetime.date(2024, 9, 1), datetime.date(2025, 6, 1))
            releve = Consommation.objects.create(
                local=locaux[0], cle_repartition=cle, date_debut=r_debut,
                date_releve=r_debut + datetime.timedelta(days=h.r.randint(1, 500)),
                index_debut=D("100"), index_fin=D("100") + h.montant(1, 200))
            occupation = presence(bail, debut, fin)
            if not occupation:
                bail.delete()
                continue
            couverts = jours(releve.date_debut, releve.date_releve)
            attendu = D("0")
            if couverts & jours(debut, fin):
                attendu = centimes(fraction(releve.quantite) * len(couverts & jours(debut, fin) & occupation)
                                   / len(couverts) * fraction(cle.prix_unitaire))
            charges = BailCalculator.calculer_provisions_mensuelles(bail, debut, fin)[0]
            taxes = BailCalculator.calculer_provisions_mensuelles(bail, debut, fin, champ='taxes')[0]
            obtenu = regulariser(bail, debut, fin)
            self.assertEqual(obtenu['total_reel'], attendu,
                             f"relevé {releve.date_debut} - {releve.date_releve}, bail {bail.date_debut} - {bail.date_fin}")
            self.assertEqual(obtenu['solde'], attendu - charges - taxes)
            bail.delete()


# --------------------------------------------------------------------------- eau au compteur réel

class EauTests(ControleFixture):

    def situation(self, h):
        immeuble, locaux = creer_immeuble(3)
        cle = CleRepartition.objects.create(immeuble=immeuble, nom="Eau", mode_repartition='CONSOMMATION',
                                            local_du_reste=locaux[2])
        # Factures qui se suivent, de durées inégales, à cheval sur les années
        jour = h.jour(datetime.date(2024, 8, 1), datetime.date(2024, 12, 15))
        factures = []
        while jour < datetime.date(2026, 2, 1):
            duree = h.r.randint(40, 200)
            factures.append(Depense.objects.create(
                immeuble=immeuble, cle_repartition=cle, date=jour + datetime.timedelta(days=duree),
                libelle="Eau", montant=h.montant(200, 2500), montant_tva=h.montant(5, 100),
                date_debut=jour, date_fin=jour + datetime.timedelta(days=duree - 1),
                volume_m3=h.montant(150, 600)))
            jour += datetime.timedelta(days=duree)
        # Relevés des deux premiers locaux : dates irrégulières, index croissants
        noeuds = {}
        for local in locaux[:2]:
            date_index, index = h.jour(datetime.date(2024, 6, 1), datetime.date(2024, 12, 20)), h.montant(0, 500)
            noeuds[local.pk] = [(date_index, index)]
            premier = True
            while date_index < datetime.date(2026, 1, 15):
                suivant = date_index + datetime.timedelta(days=h.r.randint(20, 220))
                nouvel_index = index + h.montant(1, 60)
                Consommation.objects.create(
                    local=local, cle_repartition=cle, date_releve=suivant, index_debut=index, index_fin=nouvel_index,
                    date_debut=date_index if (premier or h.r.random() < 0.5) else None)
                premier = False
                date_index, index = suivant, nouvel_index
                noeuds[local.pk].append((date_index, index))
        return immeuble, locaux, cle, factures, noeuds

    def m3_par_jour(self, noeuds, periode):
        """{jour: m³} d'un local : écart d'index entre deux relevés étalé sur les jours qui suivent
        le premier jusqu'au second inclus ; au rythme du relevé le plus proche en dehors."""
        resultat = {}
        taux = []
        for (d1, i1), (d2, i2) in zip(noeuds, noeuds[1:]):
            taux.append((d1 + UN_JOUR, d2, (fraction(i2) - fraction(i1)) / (d2 - d1).days))
        for jour in periode:
            valeur = next((t for a, b, t in taux if a <= jour <= b), None)
            if valeur is None:
                valeur = taux[0][2] if jour < taux[0][0] else taux[-1][2]
            resultat[jour] = valeur
        return resultat

    def test_eau_contre_le_calcul_jour_par_jour(self):
        h = self.h
        for _ in range(max(ITERATIONS // 4, 5)):
            _immeuble, locaux, cle, factures, noeuds = self.situation(h)
            debut, fin = datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)
            hors_taxe = h.choix(True, False)
            periode = jours(debut, fin)
            general, cout = {}, {}
            for f in factures:
                couverts = jours(f.date_debut, f.date_fin)
                montant = fraction(f.montant) - (fraction(f.montant_tva) if hors_taxe else 0)
                for jour in couverts & periode:
                    general[jour] = general.get(jour, Fraction(0)) + fraction(f.volume_m3) / len(couverts)
                    cout[jour] = cout.get(jour, Fraction(0)) + montant / len(couverts)
            prix = sum(cout.values()) / sum(general.values())
            calcul = eau.CalculEau(CleRepartition.objects.get(pk=cle.pk), debut, fin, hors_taxe=hors_taxe)
            self.assertEqual(calcul.prix_affiche(), (D(prix.numerator) / D(prix.denominator)).quantize(
                D("0.0001"), rounding=ROUND_HALF_UP))
            total_locaux = {}
            for local in locaux[:2]:
                par_jour = self.m3_par_jour(noeuds[local.pk], periode)
                total_locaux[local.pk] = par_jour
                self.assertEqual(calcul.montant_local(local), centimes(sum(par_jour.values()) * prix),
                                 f"porte {local.numero_porte}")
            reste = sum((general[j] - sum(total_locaux[pk][j] for pk in total_locaux) for j in general), Fraction(0))
            reste = max(reste, Fraction(0))
            self.assertEqual(calcul.montant_reste(), centimes(reste * prix))
            # Tout le coût est réparti quand les sous-compteurs restent sous le compteur général et que
            # les factures couvrent toute la période
            brut = sum((general[j] - sum(total_locaux[pk][j] for pk in total_locaux) for j in general), Fraction(0))
            if brut >= 0 and len(general) == len(periode):
                reparti = sum((l['montant'] for l in calcul.repartition()), D("0"))
                self.assertLessEqual(abs(reparti - centimes(sum(cout.values()))), D("0.02"))
            # Les deux semestres font l'année (m³ de chaque local)
            for local in locaux[:2]:
                annee = calcul.m3_local(local)
                s1 = calcul.m3_local(local, debut, datetime.date(2025, 6, 30))
                s2 = calcul.m3_local(local, datetime.date(2025, 7, 1), fin)
                self.assertLessEqual(abs(annee - (s1 + s2)), D("0.000002"))  # m³ affichés au millionième
                self.assertEqual(calcul._m3_local(local), calcul._m3_local(local, debut, datetime.date(2025, 6, 30))
                                 + calcul._m3_local(local, datetime.date(2025, 7, 1), fin))  # exact


# --------------------------------------------------------------------------- crédits

class CreditTests(ControleFixture):

    def test_echeanciers(self):
        """Le capital remboursé fait exactement le capital emprunté ; chaque échéance est cohérente ;
        le capital restant dû affiché est celui de l'échéancier."""
        h = self.h
        immeuble, _ = creer_immeuble(1)
        for _ in range(ITERATIONS):
            credit = CreditImmobilier.objects.create(
                immeuble=immeuble, nom_banque="Banque", capital_emprunte=h.montant(5000, 400000),
                taux_interet=h.choix(D("0"), h.montant(0, 6), h.montant(0, 6)), duree_mois=h.r.randint(1, 300),
                date_debut=h.jour(datetime.date(2015, 1, 1), datetime.date(2026, 12, 31)),
                type_credit=h.choix('AMORTISSABLE', 'AMORTISSABLE', 'IN_FINE'),
                assurance_mensuelle=h.montant(0, 60))
            echeances = CreditGenerator(credit).generer_echeancier()
            contexte = (f"{credit.type_credit} {credit.capital_emprunte} € à {credit.taux_interet} % sur "
                        f"{credit.duree_mois} mois")
            self.assertEqual(len(echeances), credit.duree_mois)
            self.assertEqual(sum(e['capital_rembourse'] for e in echeances), credit.capital_emprunte, contexte)
            self.assertEqual(echeances[-1]['capital_restant_du'], 0, contexte)
            taux = fraction(credit.taux_interet) / 1200
            restant = credit.capital_emprunte
            for e in echeances:
                self.assertEqual(e['interets'], centimes(fraction(restant) * taux), contexte)
                self.assertGreaterEqual(e['capital_rembourse'], 0, contexte)
                restant -= e['capital_rembourse']
                self.assertEqual(e['capital_restant_du'], restant, contexte)
            if credit.type_credit == 'AMORTISSABLE':
                for e in echeances[:-1]:
                    self.assertEqual(e['capital_rembourse'] + e['interets'], credit.mensualite_hors_assurance, contexte)
                # La dernière échéance rattrape les arrondis au centime des mensualités et des
                # intérêts précédents, capitalisés : au plus 0,01 x ((1+t)^n - 1) / t.
                derniere = echeances[-1]['capital_rembourse'] + echeances[-1]['interets']
                n = credit.duree_mois
                cumul = ((1 + taux) ** n - 1) / taux if taux else Fraction(n)
                self.assertLessEqual(fraction(abs(derniere - credit.mensualite_hors_assurance)),
                                     Fraction(1, 100) * cumul + Fraction(1, 100), contexte)
            # Capital restant dû à une date quelconque = celui de la dernière échéance passée
            CreditGenerator(credit).creer_echeances_en_base()
            credit = CreditImmobilier.objects.get(pk=credit.pk)
            for _i in range(4):
                jour = h.jour(credit.date_debut - datetime.timedelta(days=30),
                              credit.date_fin + datetime.timedelta(days=30))
                passees = [e for e in echeances if e['date_echeance'] <= jour]
                attendu = passees[-1]['capital_restant_du'] if passees else credit.capital_emprunte
                self.assertEqual(credit.get_capital_restant_du_at(jour), attendu, f"{contexte}, au {jour}")
            credit.delete()


# --------------------------------------------------------------------------- recalages de crédit

def echeancier_attendu(credit, mensualite, recalages):
    """Échéancier d'un crédit amortissable refait d'après les règles écrites, en
    fractions exactes, en deux temps :
    1) le contrat, jusqu'au premier recalage (exclu) : intérêts = restant x taux /
       1200 arrondi au centime, capital = mensualité - intérêts ; la dernière
       échéance du contrat (ou une échéance qui dépasserait le restant) solde le
       capital ;
    2) à partir du premier recalage : même calcul, la mensualité du recalage (s'il
       en donne une) remplace la précédente dès son échéance ; à l'échéance d'un
       recalage, le restant devient celui de la banque ; une échéance qui dépasse
       le restant est ramenée au restant et le crédit s'arrête au restant nul.

    recalages : {date: (restant réel, mensualité ou None)}.
    Returns:
        (lignes, refus) ; ligne = (date, intérêts, capital, restant, écart ou None,
        mensualité appliquée) ; refus = raison si l'application doit refuser.
    """
    t = fraction(credit.taux_interet) / 1200
    n = credit.duree_mois
    a_appliquer = sorted(recalages)
    restant = fraction(credit.capital_emprunte)
    m = fraction(mensualite)
    lignes = []

    def jour_de(k):
        return credit.date_debut + relativedelta(months=k)

    k = 0
    while not a_appliquer or jour_de(k + 1) < a_appliquer[0]:
        k += 1
        interets = fraction(centimes(restant * t))
        capital = restant if (k == n or m - interets > restant) else m - interets
        restant -= capital
        lignes.append((jour_de(k), interets, capital, restant, None, m))
        if k == n:
            return lignes, ("recalage après la fin du crédit" if a_appliquer else None)
    while True:
        k += 1
        jour = jour_de(k)
        if a_appliquer and jour > a_appliquer[0]:
            return lignes, "recalage hors des dates d'échéance"
        recalage = recalages.get(jour)
        if recalage and recalage[1]:
            m = fraction(recalage[1])
        interets = fraction(centimes(restant * t))
        capital = min(m - interets, restant)
        restant -= capital
        ecart = None
        if recalage:
            ecart = fraction(recalage[0]) - restant
            restant = fraction(recalage[0])
            a_appliquer.pop(0)
        lignes.append((jour, interets, capital, restant, ecart, m))
        if restant <= 0:
            return lignes, ("recalage après la fin du crédit" if a_appliquer else None)
        if recalage is None and not a_appliquer and capital <= 0:
            return lignes, "mensualité trop faible : jamais remboursé"
        if k > n + 600:
            return lignes, "crédit sans fin"


class RecalageCreditControleTests(ControleFixture):

    def test_recalages_contre_le_calcul_exact(self):
        """Échéancier avec 0 à 3 recalages tirés au hasard (restant dû réel autour du calcul, parfois
        nul ; mensualité parfois changée, parfois trop faible ; dates parfois hors échéance ou après la
        fin ; mensualité imposée parfois) comparé au calcul exact ; puis règles toujours vraies :
        capital remboursé - écarts = capital emprunté, échéances payées conservées, mensualité en
        vigueur, intérêts réels d'une année repris tels quels par le bilan fiscal."""
        h = self.h
        immeuble, _ = creer_immeuble(1)
        refus_vus = valides_vus = 0  # valides_vus : avec au moins un recalage
        for _ in range(ITERATIONS):
            capital = h.montant(5000, 400000)
            taux = h.choix(D("0"), h.montant(0, 6), h.montant(0, 6))
            n = h.r.randint(12, 300)
            credit = CreditImmobilier(
                immeuble=immeuble, nom_banque="Banque", capital_emprunte=capital, taux_interet=taux,
                duree_mois=n, date_debut=h.jour(datetime.date(2010, 1, 1), datetime.date(2026, 12, 31)),
                assurance_mensuelle=h.montant(0, 60))
            if h.r.random() < 0.3:
                # Mensualité de la banque, à quelques euros de la mensualité calculée
                credit.mensualite_imposee = credit.mensualite_calculee + h.montant(0, 10) - 5
                interets_1 = centimes(fraction(capital) * fraction(taux) / 1200)
                if credit.mensualite_imposee <= interets_1:
                    credit.mensualite_imposee = None
            credit.save()
            depart = credit.mensualite_imposee or credit.mensualite_calculee
            contexte = (f"{capital} € à {taux} % sur {n} mois du {credit.date_debut}, mensualité {depart}")

            # Sans recalage : le calcul exact du contrat
            sans, refus = echeancier_attendu(credit, depart, {})
            self.assertIsNone(refus)
            CreditGenerator(credit).creer_echeances_en_base()
            numeros = [e.numero_echeance for e in credit.echeances.all()]
            payees = set(h.r.sample(numeros, h.r.randint(0, min(10, len(numeros)))))
            credit.echeances.filter(numero_echeance__in=payees).update(payee=True)

            # Recalages tirés au hasard
            recalages = {}
            for k in sorted(h.r.sample(range(1, n + 25), h.r.randint(0, 3))):
                jour = credit.date_debut + relativedelta(months=k)
                if h.r.random() < 0.07:
                    jour += datetime.timedelta(days=h.r.randint(1, 27))  # pas une échéance
                calcule = sans[min(k, n) - 1][3]
                reel = 0 if h.r.random() < 0.05 else min(
                    centimes(calcule * Fraction(h.r.randint(800, 1100), 1000)), capital)
                mensualite = None
                if h.r.random() < 0.5:
                    interets = centimes(fraction(reel) * fraction(taux) / 1200)
                    if h.r.random() < 0.05:
                        mensualite = max(interets, D("1"))  # trop faible
                    else:
                        mensualite = interets + max(centimes(fraction(reel) / 200), D("1")) + h.montant(0, 1500)
                recalages[jour] = (D(reel), mensualite)
            attendu, refus = echeancier_attendu(credit, depart, recalages)
            objets = [RecalageCredit(credit=credit, date=jour, capital_restant_du_reel=reel,
                                     mensualite_hors_assurance=mensualite)
                      for jour, (reel, mensualite) in recalages.items()]
            contexte += f", recalages {recalages}"

            if refus:
                refus_vus += 1
                with self.assertRaises(ErreurEcheancier, msg=f"{contexte} : attendu « {refus} »"):
                    CreditGenerator(credit).generer_echeancier(recalages=objets)
                credit.delete()
                continue
            valides_vus += 1 if recalages else 0
            RecalageCredit.objects.bulk_create(objets)
            CreditGenerator(credit).creer_echeances_en_base()
            en_base = list(credit.echeances.order_by('numero_echeance'))
            calcul = CreditGenerator(credit).generer_echeancier()
            self.assertEqual(len(en_base), len(attendu), contexte)
            for e, ligne, a in zip(en_base, calcul, attendu):
                jour, interets, capital_rembourse, restant, ecart, _m = a
                self.assertEqual((e.date_echeance, e.interets, e.capital_rembourse, e.capital_restant_du),
                                 (jour, centimes(interets), centimes(capital_rembourse), centimes(restant)),
                                 f"{contexte}, échéance n° {e.numero_echeance}")
                self.assertEqual(ligne.get('recalage', {}).get('ecart'), None if ecart is None else centimes(ecart),
                                 f"{contexte}, écart au {jour}")
            # Tout est remboursé : capital remboursé - écarts des recalages = capital emprunté (exact)
            ecarts = sum((a[4] for a in attendu if a[4] is not None), Fraction(0))
            self.assertEqual(sum(fraction(e.capital_rembourse) for e in en_base) - ecarts, fraction(capital), contexte)
            self.assertEqual(en_base[-1].capital_restant_du, 0, contexte)
            self.assertEqual(credit.date_fin, en_base[-1].date_echeance, contexte)
            # Échéances payées conservées (même numéro)
            self.assertEqual({e.numero_echeance for e in en_base if e.payee},
                             {num for num in payees if num <= len(en_base)}, contexte)
            # Mensualité en vigueur = celle appliquée à l'échéance (quelques échéances au hasard)
            for a in h.r.sample(attendu, min(4, len(attendu))):
                self.assertEqual(credit.mensualite_en_vigueur(a[0]), centimes(a[5]), f"{contexte}, au {a[0]}")
            # Intérêts d'une année : ceux de l'attestation s'ils sont saisis, sinon la somme exacte
            annee = h.choix(*sorted({a[0].year for a in attendu}))
            calcules = centimes(sum((a[1] for a in attendu if a[0].year == annee), Fraction(0)))
            attestation = h.choix(None, h.montant(0, 20000))
            if attestation is not None:
                InteretsReelsCredit.objects.create(credit=credit, annee=annee, montant=attestation)
            self.assertEqual(RentabiliteCalculator.get_interets_annuels(immeuble, annee),
                             calcules if attestation is None else attestation, f"{contexte}, intérêts {annee}")
            bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, annee)
            self.assertEqual(bilan['charges']['interets_emprunts'],
                             calcules if attestation is None else attestation, contexte)
            credit.delete()
        # Le tirage couvre bien les deux issues (refus, et échéanciers recalés valides)
        if ITERATIONS >= 40:
            self.assertGreater(refus_vus, 0)
            self.assertGreater(valides_vus, 0)


# --------------------------------------------------------------------------- solde de tout compte

class SoldeDeToutCompteTests(ControleFixture):

    def test_solde_contre_les_quittances(self):
        """Dû jusqu'à la sortie = quittance de la période pour un bail qui s'arrête ce jour-là ;
        trop-perçu = période entière - dû ; solde = dépôt + effet de la dernière période - retenues."""
        from core.pdf_generator import PDFGenerator
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            bail = creer_bail(h, locaux[0], h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 6, 30)))
            sortie = h.jour(bail.date_debut, datetime.date(2026, 12, 31))
            p_debut, p_fin = periode_de(bail, sortie)
            du = {c: centimes(sum(du_par_periode(bail, jours(max(p_debut, bail.date_debut), sortie), c).values(),
                                  Fraction(0))) for c in ('loyer_hc', 'charges', 'taxes')}
            entier = {c: centimes(sum(du_par_periode(bail, jours(max(p_debut, bail.date_debut), p_fin), c).values(),
                                      Fraction(0))) for c in ('loyer_hc', 'charges', 'taxes')}

            def total(m):
                tva = centimes((fraction(m['loyer_hc']) + fraction(m['charges'])) * fraction(bail.taux_tva) / 100) \
                    if bail.soumis_tva else D("0")
                return m['loyer_hc'] + m['charges'] + m['taxes'] + tva

            retenues = h.choix(D("0"), h.montant(0, 500))
            for statut, effet in (("PAYE_TOTAL", total(entier) - total(du)), ("NON_PAYE", -total(du))):
                generateur = PDFGenerator(Bail.objects.get(pk=bail.pk))
                generateur.generer_solde_tout_compte(sortie, statut, retenues, "x")
                r = generateur.resultat_solde
                contexte = f"{bail.frequence_paiement} entrée {bail.date_debut}, sortie {sortie}, {statut}"
                self.assertEqual(r['du_jusqu_a_la_sortie'], total(du), contexte)
                self.assertEqual(r['impact_derniere_periode'], effet, contexte)
                self.assertEqual(r['solde'], bail.depot_garantie + effet - retenues, contexte)
            bail.delete()


# --------------------------------------------------------------------------- autres calculs

class AutresCalculsTests(ControleFixture):

    def test_memes_periodes_partout(self):
        """Quittances, envois automatiques, point comptable et liste des périodes découpent les
        périodes de paiement de la même façon (depuis le mois d'entrée)."""
        from core import comptable, envois
        from core.views import generer_periodes_disponibles
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            bail = creer_bail(h, locaux[0], h.jour(datetime.date(2022, 1, 1), datetime.date(2026, 6, 30)))
            jour = h.jour(bail.date_debut, datetime.date(2027, 6, 30))
            attendu = periode_de(bail, jour)[0]
            self.assertEqual(BailCalculator.debut_periode_paiement(bail, jour), attendu)
            self.assertEqual(envois.periode_en_cours(bail, jour), attendu)
            self.assertEqual(BailCalculator.fin_periode_paiement(bail, attendu), periode_de(bail, jour)[1])
            self.assertIn(attendu, list(comptable._periodes(bail, attendu, jour)))
            proposees = {p['value'] for p in generer_periodes_disponibles(bail)}
            for valeur in proposees:
                debut = datetime.date.fromisoformat(valeur)
                self.assertEqual(periode_de(bail, debut)[0], debut, f"{bail.frequence_paiement} {bail.date_debut}")
            bail.delete()

    def test_tva_du_trimestre_egale_aux_quittances(self):
        """TVA collectée du point comptable = somme des TVA des quittances des périodes qui
        commencent dans le trimestre, plus la TVA des régularisations faites dans le trimestre."""
        from core import comptable
        h = self.h
        for _ in range(max(ITERATIONS // 8, 3)):
            Bail.objects.all().delete()  # le point comptable porte sur tous les baux de la base
            _immeuble, locaux = creer_immeuble(3)
            baux = [creer_bail(h, local, h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 12, 31)))
                    for local in locaux]
            annee, trimestre = h.choix(2025, 2026), h.r.randint(1, 4)
            debut, fin = comptable.bornes(annee, trimestre)
            attendu = D("0")
            for bail in baux:
                if not bail.soumis_tva:
                    continue
                jour = debut
                while jour <= fin:
                    p_debut = periode_de(bail, jour)[0]
                    if p_debut == jour and presence(bail, jour, periode_de(bail, jour)[1]):
                        attendu += BailCalculator.calculer_montants_periode(bail, jour)['montant_tva']
                    jour += UN_JOUR
            self.assertEqual(comptable.contenu(annee, trimestre)['total_tva_collectee'], attendu)

    def test_revision_de_loyer(self):
        h = self.h
        _, locaux = creer_immeuble(1)
        for _ in range(ITERATIONS):
            bail = creer_bail(h, locaux[0], h.jour(datetime.date(2022, 1, 1), datetime.date(2025, 6, 30)))
            ancien_indice, nouvel_indice = h.montant(100, 150), h.montant(100, 160)
            BailTarification.objects.filter(bail=bail).update(indice_reference=ancien_indice)
            bail = Bail.objects.get(pk=bail.pk)
            application = h.jour(bail.date_debut + UN_JOUR, datetime.date(2027, 12, 31))
            reference = tarif_du_jour(list(bail.tarifications.all()), application - UN_JOUR)
            revision = BailCalculator.calculer_revision_irl(bail, nouvel_indice, date_application=application)
            self.assertEqual(revision['ancien_loyer'], reference.loyer_hc)
            self.assertEqual(revision['nouveau_loyer'], centimes(
                fraction(reference.loyer_hc) * fraction(nouvel_indice) / fraction(ancien_indice)))
            bail.delete()

    def test_bilan_fiscal(self):
        """Résultat = loyers - charges non récupérables - intérêts - assurance ; intérêts et
        assurance = ceux des échéances de l'année."""
        from core.models import ChargeFiscale
        from core.patrimoine_calculators import FiscaliteCalculator
        h = self.h
        for _ in range(max(ITERATIONS // 8, 3)):
            immeuble, locaux = creer_immeuble(2)
            for local in locaux:
                creer_bail(h, local, h.jour(datetime.date(2023, 1, 1), datetime.date(2025, 12, 31)))
            credit = CreditImmobilier.objects.create(
                immeuble=immeuble, nom_banque="B", capital_emprunte=h.montant(20000, 200000),
                taux_interet=h.montant(1, 5), duree_mois=h.r.randint(24, 240),
                date_debut=h.jour(datetime.date(2018, 1, 1), datetime.date(2025, 6, 1)),
                assurance_mensuelle=h.montant(0, 40))
            CreditGenerator(credit).creer_echeances_en_base()
            charges = interets_saisis = D("0")
            for type_charge in ('TAXE_FONCIERE', 'ASSURANCE_PNO', 'TRAVAUX', 'INTERETS'):
                montant = h.montant(50, 3000)
                ChargeFiscale.objects.create(immeuble=immeuble, type_charge=type_charge, annee=2025, montant=montant,
                                             date_facture=datetime.date(2025, 5, 1))
                if type_charge == 'INTERETS':
                    interets_saisis = montant  # ne sert que si l'échéancier n'a pas d'intérêts cette année-là
                else:
                    charges += montant
            ChargeFiscale.objects.create(immeuble=immeuble, type_charge='TRAVAUX', annee=2024, montant=D("999"))
            echeances = [e for e in credit.echeances.all() if e.date_echeance.year == 2025]
            interets = sum((e.interets for e in echeances), D("0")) or interets_saisis
            assurance = sum((e.assurance for e in echeances), D("0"))
            immeuble = Immeuble.objects.get(pk=immeuble.pk)
            bilan = FiscaliteCalculator.generer_bilan_fiscal(immeuble, 2025)
            loyers = sum((centimes(v) for bail in Bail.objects.filter(local__immeuble=immeuble)
                          for v in du_par_periode(bail, presence(bail, datetime.date(2025, 1, 1),
                                                                 datetime.date(2025, 12, 31)), 'loyer_hc').values()),
                         D("0"))
            self.assertEqual(bilan['revenus']['loyers_bruts'], loyers)
            self.assertEqual(bilan['charges']['total_charges_deductibles'], charges)
            self.assertEqual(bilan['charges']['interets_emprunts'], interets)
            self.assertEqual(bilan['charges']['assurance_emprunt'], assurance)
            self.assertEqual(bilan['resultat']['resultat_foncier'], loyers - charges - interets - assurance)

    def test_onglet_charges(self):
        """Onglet Charges : total = réparti + non réparti ; la somme des parts des locaux fait le
        total réparti (au centime par part près)."""
        from core.charges import charges_de_l_annee
        h = self.h
        for _ in range(max(ITERATIONS // 4, 5)):
            immeuble, locaux = creer_immeuble(3)
            cles = []
            for nom in ("A", "B"):
                cle = CleRepartition.objects.create(immeuble=immeuble, nom=nom)
                for local in locaux:
                    if h.r.random() < 0.8:
                        QuotePart.objects.create(cle=cle, local=local, valeur=h.montant(1, 300))
                cles.append(cle)
            for i in range(h.r.randint(2, 9)):
                Depense.objects.create(immeuble=immeuble, cle_repartition=h.choix(cles[0], cles[1], None),
                                       date=h.jour(datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                                       libelle=f"D{i}", montant=h.montant(5, 2000))
            resultat = charges_de_l_annee(immeuble, 2025)
            self.assertEqual(resultat['total'], sum((d.montant for d in immeuble.depenses.all()), D("0")))
            self.assertEqual(resultat['total'], resultat['total_reparti'] + resultat['total_non_reparti'])
            parts = sum((l['depenses'] for l in resultat['par_local']), D("0"))
            marge = D("0.005") * len(resultat['lignes']) * len(locaux)
            self.assertLessEqual(abs(parts - resultat['total_reparti']), marge)


# --------------------------------------------------------------------------- copropriété

class CoproprieteTests(ControleFixture):
    """Relevés du syndic tirés au hasard (appels trimestriels ou quelconques, fonds de travaux, soldes
    positifs ou négatifs, avec ou sans total locatif réel) : découpage, part locative des soldes,
    aide 2044 et régularisation du locataire refaits indépendamment."""

    def situation(self, h):
        immeuble, locaux = creer_immeuble(h.choix(1, 1, 2))
        if len(locaux) > 1:
            cle = CleRepartition.objects.create(immeuble=immeuble, nom="Charges de copropriété")
            for local in locaux:
                QuotePart.objects.create(cle=cle, local=local, valeur=h.montant(1, 900))
        appels, soldes = {}, {}
        for exercice in (2024, 2025):
            debut_ex, fin_ex = datetime.date(exercice, 1, 1), datetime.date(exercice, 12, 31)
            if h.r.random() < 0.6:
                periodes = [(datetime.date(exercice, m, 1), datetime.date(exercice, m, 1) + relativedelta(months=3) - UN_JOUR)
                            for m in (1, 4, 7, 10)]
            else:
                periodes = []
                for _ in range(h.r.randint(1, 3)):
                    p_debut = h.jour(debut_ex, fin_ex)
                    periodes.append((p_debut, h.jour(p_debut, fin_ex)))
            appels[exercice] = []
            for p_debut, p_fin in periodes:
                montant = h.montant(20, 900)
                fonds = h.choix(D("0"), (montant * D(h.r.randint(0, 10)) / 100).quantize(D("0.01")))
                part = D(h.r.randint(0, int((montant - fonds) * 100))) / 100
                nature = 'TRAVAUX' if h.r.random() < 0.15 else 'PROVISION'
                appels[exercice].append(ReleveCopropriete.objects.create(
                    immeuble=immeuble, nature=nature, date=h.jour(p_debut - datetime.timedelta(days=20), p_debut),
                    date_debut=p_debut, date_fin=p_fin, montant=montant, part_locative=part, fonds_travaux=fonds))
            if h.r.random() < 0.75:
                total_parts = sum((r.part_locative for r in appels[exercice]), D("0"))
                reel = h.choix(None, D(h.r.randint(0, int(total_parts * 130) + 100)) / 100)
                soldes[exercice] = ReleveCopropriete.objects.create(
                    immeuble=immeuble, nature='SOLDE',
                    date=h.jour(datetime.date(exercice + 1, 1, 10), datetime.date(exercice + 1, 6, 30)),
                    date_debut=debut_ex, date_fin=fin_ex, montant=h.montant(-400, 400), locatif_reel_exercice=reel)
        return immeuble, locaux, appels, soldes

    @staticmethod
    def part_du_solde(solde, appels):
        """Total locatif réel - parts des appels ; sans total réel : même proportion que les appels."""
        parts = sum((fraction(r.part_locative) for r in appels), Fraction(0))
        if solde.locatif_reel_exercice is not None:
            return fraction(solde.locatif_reel_exercice) - parts
        base = sum((fraction(r.montant) - fraction(r.fonds_travaux) for r in appels), Fraction(0))
        return centimes(fraction(solde.montant) * parts / base) if base else D("0")

    def test_copropriete_contre_le_calcul_independant(self):
        h = self.h
        for _ in range(max(ITERATIONS // 4, 5)):
            immeuble, locaux, appels, soldes = self.situation(h)
            contexte = f"appels {[(r.date_debut, r.montant, r.part_locative) for a in appels.values() for r in a]}"
            # Un appel modifié depuis un objet resté en mémoire (liens inconnus) ne crée aucune fiche en double
            if h.r.random() < 0.5:
                perime = ReleveCopropriete.objects.get(pk=h.choix(*appels[2024], *appels[2025]).pk)
                perime.depense_id = perime.charge_id = perime.charge_fonds_id = None
                perime.part_locative = D(h.r.randint(0, int((perime.montant - perime.fonds_travaux) * 100))) / 100
                perime.save()
            appels = {e: [ReleveCopropriete.objects.get(pk=r.pk) for r in a] for e, a in appels.items()}
            soldes = {e: ReleveCopropriete.objects.get(pk=r.pk) for e, r in soldes.items()}
            releves = list(ReleveCopropriete.objects.filter(immeuble=immeuble))
            self.assertEqual(Depense.objects.filter(immeuble=immeuble).count(),
                             len([r for r in releves if r.depense_id]), contexte)
            # 1. Chaque relevé = dépense locative + charge non récupérable + fonds de travaux, au centime
            for releve in releves:
                morceaux = [f.montant for f in (releve.depense, releve.charge, releve.charge_fonds) if f]
                self.assertEqual(sum(morceaux, D("0")), releve.montant, contexte)
                self.assertEqual(releve.charge_fonds.montant if releve.charge_fonds else D("0"), releve.fonds_travaux)
            # 2. Part locative des soldes ; un exercice soldé avec son total réel répartit exactement ce total
            for exercice, solde in soldes.items():
                attendu = self.part_du_solde(solde, appels[exercice])
                self.assertEqual(solde.part_locative, attendu, contexte)
                if solde.locatif_reel_exercice is not None:
                    reparti = sum((r.depense.montant for r in [*appels[exercice], solde] if r.depense_id), D("0"))
                    self.assertEqual(reparti, solde.locatif_reel_exercice, contexte)
            # 3. Non récupérable de l'exercice (charges de l'année fiscale) = total - locatif - fonds
            for exercice in (2024, 2025):
                lignes = appels[exercice] + ([soldes[exercice]] if exercice in soldes else [])
                attendu = sum((fraction(r.montant) - fraction(r.fonds_travaux) for r in lignes), Fraction(0))
                attendu -= sum((fraction(r.part_locative) for r in lignes[:len(appels[exercice])]), Fraction(0))
                if exercice in soldes:
                    attendu -= fraction(self.part_du_solde(soldes[exercice], appels[exercice]))
                obtenu = sum((c.montant for c in ChargeFiscale.objects.filter(
                    immeuble=immeuble, annee=exercice, type_charge='FRAIS_COPROPRIETE')), D("0"))
                self.assertEqual(obtenu, D(attendu.numerator) / attendu.denominator, contexte)
            # 4. Aide 2044, année par année (années de PAIEMENT)
            from core import copropriete
            tous = [r for a in appels.values() for r in a] + list(soldes.values())
            for annee in (2024, 2025, 2026):
                payes = [r for r in tous if r.date.year == annee]
                l229 = sum((r.montant - r.fonds_travaux for r in payes
                            if r.nature != 'SOLDE' or r.montant > 0), D("0"))
                l230 = None
                for exercice, solde in soldes.items():
                    if solde.date.year != annee:
                        continue
                    locatif = (solde.locatif_reel_exercice if solde.locatif_reel_exercice is not None else
                               sum((r.part_locative for r in appels[exercice]), D("0"))
                               + self.part_du_solde(solde, appels[exercice]))
                    l230 = (l230 or D("0")) + locatif + max(-solde.montant, D("0"))
                aide = copropriete.aide_2044(immeuble, annee)
                self.assertEqual(aide['ligne_229'], l229, f"{annee} {contexte}")
                self.assertEqual(aide['ligne_230'], l230, f"{annee} {contexte}")
                self.assertEqual(aide['fonds_travaux'], sum((r.fonds_travaux for r in payes), D("0")))
            # 5. Régularisation du locataire, refaite jour par jour avec les dépenses créées
            debut = h.jour(datetime.date(2023, 6, 1), datetime.date(2025, 6, 30))
            bail = creer_bail(h, locaux[0], debut, h.choix(None, h.jour(debut + datetime.timedelta(days=30),
                                                                         datetime.date(2026, 12, 31))))
            depenses = list(Depense.objects.filter(immeuble=immeuble).select_related('cle_repartition'))
            for r_debut, r_fin in ((datetime.date(2024, 1, 1), datetime.date(2024, 12, 31)),
                                   (datetime.date(2025, 1, 1), datetime.date(2025, 12, 31)),
                                   (datetime.date(2024, 7, 1), datetime.date(2025, 6, 30))):
                if not presence(bail, r_debut, r_fin):
                    continue
                attendu = RegularisationTests.attendu(None, bail, depenses, r_debut, r_fin)
                obtenu = regulariser(bail, r_debut, r_fin)
                for cle, valeur in attendu.items():
                    self.assertEqual(obtenu[cle], valeur, f"{cle} régularisation {r_debut} - {r_fin} : {contexte}")
