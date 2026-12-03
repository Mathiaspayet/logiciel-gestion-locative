"""
Générateur PDF unifié pour tous les documents de gestion locative.
"""
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.lib import colors
from datetime import datetime
import calendar
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

logger = logging.getLogger(__name__)

CENTIME = Decimal('0.01')


def format_euro(montant):
    """Formate un montant en euros : 1 234,56 €"""
    try:
        return f"{montant:,.2f}".replace(",", " ").replace(".", ",") + " €"
    except (ValueError, TypeError):
        return "0,00 €"


def _taux(taux):
    """20.00 -> « 20 » ; 5.50 -> « 5,5 »."""
    return format(Decimal(taux).quantize(Decimal('0.01')), 'f').rstrip('0').rstrip('.').replace('.', ',')


def _nombre_fr(nombre):
    return str(nombre).replace('.', ',')


class PDFGenerator:
    """
    Classe unifiée pour la génération de tous les PDFs de gestion locative.

    Mutualise les en-têtes, cadres bailleur/locataire, et fonctions communes.
    """

    def __init__(self, bail):
        """
        Initialise le générateur PDF pour un bail donné.

        Args:
            bail: Instance de Bail
        """
        self.bail = bail
        self.p = None
        self.response = None

    def _draw_header_standard(self, titre, sous_titre=""):
        """
        Dessine l'en-tête standardisé gris avec titre centré.

        Args:
            titre (str): Titre principal (ex: "QUITTANCE DE LOYER")
            sous_titre (str): Sous-titre optionnel (ex: "Période du ...")
        """
        # Fond gris clair
        self.p.setFillColor(colors.HexColor("#E0E0E0"))
        self.p.rect(1*cm, 26*cm, 19*cm, 2.5*cm, fill=1, stroke=0)
        self.p.setFillColor(colors.black)

        # Titre principal
        self.p.setFont("Helvetica-Bold", 16)
        self.p.drawCentredString(10.5*cm, 27.2*cm, titre)

        # Sous-titre
        if sous_titre:
            self.p.setFont("Helvetica", 11)
            self.p.drawCentredString(10.5*cm, 26.4*cm, sous_titre)

    def _draw_bailleur_locataire_boxes(self):
        """
        Dessine les cadres BAILLEUR (gauche) et LOCATAIRE (droite) standardisés.

        Utilise les données du bail (propriétaire et premier occupant).
        """
        # --- Cadre BAILLEUR (Gauche) ---
        self.p.setStrokeColor(colors.grey)
        self.p.rect(1*cm, 21.5*cm, 9*cm, 3.5*cm)  # Cadre

        # Titre cadre bailleur
        self.p.setFillColor(colors.HexColor("#F5F5F5"))
        self.p.rect(1*cm, 24.2*cm, 9*cm, 0.8*cm, fill=1, stroke=1)
        self.p.setFillColor(colors.black)
        self.p.setFont("Helvetica-Bold", 11)
        self.p.drawCentredString(5.5*cm, 24.4*cm, "BAILLEUR")

        # Contenu bailleur
        self.p.setFont("Helvetica", 10)
        y_text = 23.5*cm
        proprietaire = self.bail.local.immeuble.proprietaire

        if proprietaire:
            self.p.drawString(1.5*cm, y_text, proprietaire.nom)
            self.p.drawString(1.5*cm, y_text - 0.5*cm, proprietaire.adresse)
            self.p.drawString(1.5*cm, y_text - 1.0*cm, f"{proprietaire.code_postal} {proprietaire.ville}")
        else:
            self.p.drawString(1.5*cm, y_text, self.bail.local.immeuble.nom)
            self.p.drawString(1.5*cm, y_text - 0.5*cm, self.bail.local.immeuble.adresse)
            self.p.drawString(1.5*cm, y_text - 1.0*cm, f"{self.bail.local.immeuble.code_postal} {self.bail.local.immeuble.ville}")

        # --- Cadre LOCATAIRE (Droite) ---
        self.p.rect(11*cm, 21.5*cm, 9*cm, 3.5*cm)

        # Titre cadre locataire
        self.p.setFillColor(colors.HexColor("#F5F5F5"))
        self.p.rect(11*cm, 24.2*cm, 9*cm, 0.8*cm, fill=1, stroke=1)
        self.p.setFillColor(colors.black)
        self.p.setFont("Helvetica-Bold", 11)
        self.p.drawCentredString(15.5*cm, 24.4*cm, "LOCATAIRE")

        # Contenu locataire
        self.p.setFont("Helvetica", 10)
        y_text = 23.5*cm
        occupant = self.bail.occupants.filter(role='LOCATAIRE').first()

        if occupant:
            self.p.drawString(11.5*cm, y_text, f"{occupant.nom} {occupant.prenom}")
            self.p.drawString(11.5*cm, y_text - 0.5*cm, self.bail.local.immeuble.adresse)
            self.p.drawString(11.5*cm, y_text - 1.0*cm, f"{self.bail.local.immeuble.code_postal} {self.bail.local.immeuble.ville}")
            self.p.drawString(11.5*cm, y_text - 1.5*cm, f"Local: {self.bail.local.numero_porte}")
        else:
            self.p.drawString(11.5*cm, y_text, "Locataire")
            self.p.drawString(11.5*cm, y_text - 0.5*cm, self.bail.local.numero_porte)

    def _get_tarif_or_error(self, target_date):
        """
        Récupère la tarification pour une date donnée avec gestion d'erreur.

        Args:
            target_date (date): Date cible

        Returns:
            BailTarification: Tarification trouvée

        Raises:
            TarificationNotFoundError: Si aucune tarification trouvée
        """
        from .exceptions import TarificationNotFoundError

        tarif = self.bail.get_tarification_at(target_date)

        if not tarif:
            logger.error(f"Tarification introuvable pour {target_date} sur {self.bail}")
            raise TarificationNotFoundError(target_date, self.bail)

        return tarif

    def _draw_table_header(self, y, columns):
        """
        Dessine un en-tête de tableau standardisé.

        Args:
            y (float): Position Y
            columns (list): Liste de tuples (x, width, label)

        Returns:
            float: Nouvelle position Y après l'en-tête
        """
        # Fond gris pour en-tête
        self.p.setFillColor(colors.HexColor("#E0E0E0"))
        self.p.rect(2*cm, y - 0.2*cm, 17*cm, 0.8*cm, fill=1, stroke=1)
        self.p.setFillColor(colors.black)

        # Texte en-tête
        self.p.setFont("Helvetica-Bold", 9)
        for x, width, label in columns:
            self.p.drawString(x, y, label)

        return y - 1*cm

    def _format_date(self, dt):
        """Formate une date en français (JJ/MM/AAAA)."""
        if isinstance(dt, str):
            dt = datetime.strptime(dt, '%Y-%m-%d').date()
        return dt.strftime('%d/%m/%Y')

    def generer_quittance(self, periodes):
        """
        Génère une quittance de loyer pour une ou plusieurs périodes.

        Args:
            periodes (list): Premiers jours des périodes (date ou str 'YYYY-MM-DD')

        Returns:
            bytes: Contenu du PDF généré
        """
        return self._generer_document_periodique(periodes, avis_echeance=False)

    def generer_avis_echeance(self, periodes):
        """
        Génère un avis d'échéance (appel de loyer) pour une ou plusieurs périodes.

        Args:
            periodes (list): Premiers jours des périodes (date ou str 'YYYY-MM-DD')

        Returns:
            bytes: Contenu du PDF généré
        """
        return self._generer_document_periodique(periodes, avis_echeance=True)

    def _generer_document_periodique(self, periodes, avis_echeance):
        """
        Quittance et avis d'échéance : même calcul, seuls les textes changent.

        Les montants viennent de BailCalculator.calculer_montants_periode : le mois
        d'entrée ou de sortie, et une révision en cours de période, sont facturés
        au prorata des jours.
        """
        from io import BytesIO
        from .calculators import BailCalculator

        nom_document = "avis d'échéance" if avis_echeance else "quittance"
        logger.info(f"Génération {nom_document} pour {self.bail}, {len(periodes)} période(s)")

        debuts_periodes = sorted(
            datetime.strptime(p, '%Y-%m-%d').date() if isinstance(p, str) else p
            for p in periodes
        )

        # Tous les calculs avant de dessiner : une période invalide arrête tout,
        # sans PDF à moitié produit.
        calculs = [
            BailCalculator.calculer_montants_periode(self.bail, debut_periode)
            for debut_periode in debuts_periodes
        ]

        buffer = BytesIO()
        self.p = canvas.Canvas(buffer, pagesize=A4)

        for montants in calculs:
            periode_txt = (
                f"{self._format_date(montants['debut'])} au {self._format_date(montants['fin'])}"
            )
            if avis_echeance:
                self._draw_header_standard("AVIS D'ÉCHÉANCE", f"Échéance du {periode_txt}")
            else:
                self._draw_header_standard("QUITTANCE DE LOYER", f"Période du {periode_txt}")

            self._draw_bailleur_locataire_boxes()

            y = 19*cm
            self.p.setFont("Helvetica-Bold", 12)
            self.p.drawString(2*cm, y, "MONTANT À PAYER" if avis_echeance else "DÉTAIL DU PAIEMENT")
            y -= 1*cm

            def draw_line(label, montant, bold=False):
                nonlocal y
                self.p.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
                self.p.drawString(3*cm, y, label)
                self.p.drawRightString(18*cm, y, format_euro(montant))
                y -= 0.6*cm

            draw_line("Loyer hors charges", montants['loyer_hc'])
            if montants['charges'] > 0:
                label_charges = (
                    "Provisions sur charges" if self.bail.type_charges == 'PROVISION'
                    else "Forfait de charges"
                )
                draw_line(label_charges, montants['charges'])
            if montants['taxes'] > 0:
                draw_line("Taxes et contributions", montants['taxes'])
            if self.bail.soumis_tva:
                draw_line(f"TVA ({self.bail.taux_tva}%)", montants['montant_tva'])

            y -= 0.3*cm
            self.p.setStrokeColor(colors.black)
            self.p.line(3*cm, y, 18*cm, y)
            y -= 0.7*cm

            draw_line("TOTAL À PAYER" if avis_echeance else "TOTAL PAYÉ", montants['total'], bold=True)

            if montants['est_prorata']:
                y -= 0.3*cm
                self.p.setFont("Helvetica-Oblique", 9)
                if montants['nb_jours_dus'] < montants['nb_jours_periode']:
                    self.p.drawString(
                        2*cm, y,
                        f"Montants calculés au prorata : {montants['nb_jours_dus']} jour(s) "
                        f"sur {montants['nb_jours_periode']}."
                    )
                    y -= 0.5*cm
                if len(montants['segments']) > 1:
                    revision = montants['segments'][-1]['debut']
                    self.p.drawString(
                        2*cm, y,
                        f"Nouveau loyer applicable au {self._format_date(revision)} : "
                        f"période répartie entre les deux tarifs."
                    )
                    y -= 0.5*cm

            y -= 1*cm
            if avis_echeance:
                # Terme à échoir : le loyer est dû au premier jour de la période.
                self.p.setFont("Helvetica-Bold", 10)
                self.p.drawString(2*cm, y, f"À payer avant le : {self._format_date(montants['debut'])}")
            else:
                self.p.setFont("Helvetica-Oblique", 9)
                self.p.drawString(
                    2*cm, y,
                    "Je soussigné(e) certifie avoir reçu la somme indiquée ci-dessus "
                    "au titre du loyer et des charges."
                )
                y -= 0.7*cm
                self.p.setFont("Helvetica", 9)
                self.p.drawString(
                    2*cm, y,
                    f"Fait à {self.bail.local.immeuble.ville}, le "
                    f"{timezone.localdate().strftime('%d/%m/%Y')}"
                )

            self.p.showPage()

        self.p.save()
        pdf_content = buffer.getvalue()
        buffer.close()

        logger.info(f"Document généré ({nom_document}) : {len(pdf_content)} bytes")
        return pdf_content

    def _check_and_new_page(self, y, min_height=2*cm):
        """
        Vérifie si on doit créer une nouvelle page et retourne la nouvelle position y.

        Args:
            y (float): Position Y actuelle
            min_height (float): Hauteur minimale requise (défaut: 2cm)

        Returns:
            float: Nouvelle position Y
        """
        if y < min_height:
            self.p.showPage()
            # Mini-header sur nouvelle page
            self.p.setFont("Helvetica-Bold", 10)
            self.p.drawString(2*cm, 28*cm, "RÉGULARISATION DE CHARGES (suite)")
            return 27*cm
        return y

    def generer_regularisation(self, date_debut, date_fin, enregistrer_historique=True):
        """
        Génère le décompte de régularisation de charges sur une période donnée.

        Args:
            date_debut (date): Date de début de la période
            date_fin (date): Date de fin de la période
            enregistrer_historique (bool): Si True, sauvegarde dans la table Regularisation

        Returns:
            bytes: Contenu du PDF généré
        """
        from io import BytesIO
        from django.db.models import Q
        from .models import Depense, Consommation, Ajustement, Regularisation
        from .calculators import BailCalculator

        logger.info(f"Génération régularisation pour {self.bail}, période {date_debut} au {date_fin}")

        # Convertir en date si string
        if isinstance(date_debut, str):
            date_debut = datetime.strptime(date_debut, '%Y-%m-%d').date()
        if isinstance(date_fin, str):
            date_fin = datetime.strptime(date_fin, '%Y-%m-%d').date()

        # Provisions versées (calculées par BailCalculator) : sur charges ET sur
        # taxes (taxe foncière, TEOM... refacturées) ; les dépenses réelles
        # comprennent ces taxes, les acomptes versés pour elles doivent donc
        # aussi être déduits.
        provisions_charges, details_provisions = BailCalculator.calculer_provisions_mensuelles(
            self.bail, date_debut, date_fin
        )
        provisions_taxes, details_taxes = BailCalculator.calculer_provisions_mensuelles(
            self.bail, date_debut, date_fin, champ='taxes'
        )
        total_provisions = provisions_charges + provisions_taxes

        # Calcul de la durée et présence
        nb_jours_periode = (date_fin - date_debut).days + 1
        debut_occup = max(date_debut, self.bail.date_debut)
        fin_occup = date_fin if not self.bail.date_fin else min(date_fin, self.bail.date_fin)

        nb_jours_presence = 0
        if debut_occup <= fin_occup:
            nb_jours_presence = (fin_occup - debut_occup).days + 1

        ratio_temps = (
            Decimal(nb_jours_presence) / Decimal(nb_jours_periode)
            if nb_jours_periode > 0 else Decimal('0')
        )

        # Liste des détails calculs pour annexe
        details_calculs = []
        details_calculs.append("--- PARAMÈTRES GÉNÉRAUX ---")
        details_calculs.append(f"Période Régul : {date_debut} au {date_fin} ({nb_jours_periode} jours)")
        details_calculs.append(f"Présence Locataire : {nb_jours_presence} jours (Ratio global : {ratio_temps:.6f})")
        # Copropriété : solde du syndic pas encore reçu, part locative estimée...
        from core import copropriete
        avertissements = copropriete.avertissements_regularisation(self.bail.local.immeuble, date_debut, date_fin)
        for avertissement in avertissements:
            details_calculs.append(f"ATTENTION : {avertissement}")
        details_calculs.append("")
        details_calculs.append("--- DÉTAIL DÉPENSES ---")

        # Récupérer les dépenses avec select_related pour éviter les N+1 queries
        depenses = Depense.objects.filter(
            Q(immeuble=self.bail.local.immeuble) &
            (
                Q(date__range=[date_debut, date_fin]) |
                Q(date_debut__lte=date_fin, date_fin__gte=date_debut)
            )
        ).select_related('cle_repartition').distinct()
        # Une facture qui porte sa période ne compte que si cette période touche la régularisation
        # (ex. solde de copropriété reçu en mars pour l'exercice précédent) : pas de ligne à 0 €.
        depenses = [d for d in depenses if not (d.date_debut and d.date_fin)
                    or (d.date_debut <= date_fin and d.date_fin >= date_debut)]

        # Eau au compteur réel (core/eau.py) : ses factures sont réparties par les
        # compteurs plus bas, jamais par des quote-parts.
        from . import eau
        cles_eau = [c for c in self.bail.local.immeuble.cles_repartition.filter(mode_repartition='CONSOMMATION')
                    if eau.utilise_le_compteur_reel(c)]
        depenses = [d for d in depenses if d.cle_repartition_id not in {c.pk for c in cles_eau}]

        # Pré-charger les quote-parts pour le local concerné (évite N+1 queries dans la boucle)
        from .models import QuotePart
        local_quote_parts = {
            qp.cle_id: qp.valeur
            for qp in QuotePart.objects.filter(local=self.bail.local)
        }
        # Pré-charger les totaux par clé
        from django.db.models import Sum as AggSum
        cle_ids = [d.cle_repartition_id for d in depenses if d.cle_repartition_id]
        cle_totals = dict(
            QuotePart.objects.filter(cle_id__in=cle_ids)
            .values_list('cle_id')
            .annotate(total=AggSum('valeur'))
            .values_list('cle_id', 'total')
        )

        total_part_locataire = Decimal('0')

        # Créer PDF en mémoire
        buffer = BytesIO()
        self.p = canvas.Canvas(buffer, pagesize=A4)

        # EN-TÊTE
        sous_titre = f"Période du {self._format_date(date_debut)} au {self._format_date(date_fin)}"
        self._draw_header_standard("RÉGULARISATION DE CHARGES", sous_titre)

        # CADRES BAILLEUR / LOCATAIRE
        self._draw_bailleur_locataire_boxes()

        # Temps de présence
        self.p.setFont("Helvetica-Oblique", 8)
        self.p.drawString(2*cm, 20.5*cm, f"Temps de présence du locataire : {nb_jours_presence} jours sur {nb_jours_periode} jours (Prorata : {ratio_temps*100:.2f}%)")

        # TABLEAU DES DÉPENSES
        y = 19*cm
        self.p.setFont("Helvetica-Bold", 10)
        self.p.drawString(2*cm, y, "Détail des dépenses réelles :")
        y -= 0.8*cm

        # En-tête tableau
        self.p.setFont("Helvetica-Bold", 9)
        self.p.drawString(2*cm, y, "Nature")
        # Bail soumis à la TVA : le propriétaire récupère la TVA de ses factures sur la part de ce
        # locataire ; on part du hors taxe et on ajoute la TVA sur le solde des charges (pas des taxes).
        tva_bail = self.bail.soumis_tva
        part_taxes = Decimal('0')
        sans_tva_connue = []
        self.p.drawString(12*cm, y, "Montant HT" if tva_bail else "Montant Immeuble")
        self.p.drawString(16*cm, y, "Votre Quote-part")
        self.p.setLineWidth(0.5)
        self.p.line(2*cm, y - 0.2*cm, 19*cm, y - 0.2*cm)
        y -= 0.5*cm

        # Lignes de dépenses
        self.p.setFont("Helvetica", 8)
        for depense in depenses:
            cle = depense.cle_repartition
            if cle:
                qp_valeur = local_quote_parts.get(cle.id)
                total_cle = cle_totals.get(cle.id, 0)

                if qp_valeur and total_cle > 0:
                    base = depense.montant_ht if tva_bail else depense.montant
                    if tva_bail and depense.montant_tva is None and not depense.est_une_taxe:
                        sans_tva_connue.append(depense.libelle)
                    part_theorique = (base * qp_valeur) / total_cle
                    montant_affiche = format_euro(depense.montant)
                    if tva_bail and base != depense.montant:
                        montant_affiche = f"{format_euro(depense.montant)} TTC, {format_euro(base)} HT"

                    # LOGIQUE PRORATA INTELLIGENTE
                    if depense.date_debut and depense.date_fin:
                        duree_depense = (depense.date_fin - depense.date_debut).days + 1
                        if duree_depense <= 0:
                            duree_depense = 1

                        start_inter = max(depense.date_debut, date_debut)
                        end_inter = min(depense.date_fin, date_fin)
                        start_final = max(start_inter, debut_occup)
                        end_final = min(end_inter, fin_occup)

                        nb_jours_facturables = 0
                        if start_final <= end_final:
                            nb_jours_facturables = (end_final - start_final).days + 1

                        # Une seule division (numérateur exact), puis un seul arrondi
                        part_reelle = (
                            (base * qp_valeur * nb_jours_facturables) / (total_cle * duree_depense)
                        ).quantize(CENTIME, rounding=ROUND_HALF_UP)

                        details_calculs.append(f"[Dépense] {depense.libelle} ({montant_affiche})")
                        details_calculs.append(f"  > Période facture : {depense.date_debut} au {depense.date_fin} ({duree_depense} jours)")
                        details_calculs.append(f"  > Intersection présence : {nb_jours_facturables} jours")
                        details_calculs.append(f"  > Calcul : {part_theorique:.2f}€ x ({nb_jours_facturables}/{duree_depense}) = {part_reelle:.2f}€")
                    else:
                        if not (date_debut <= depense.date <= date_fin):
                            continue
                        part_reelle = (
                            (base * qp_valeur * nb_jours_presence) / (total_cle * nb_jours_periode)
                        ).quantize(CENTIME, rounding=ROUND_HALF_UP)

                        details_calculs.append(f"[Dépense] {depense.libelle} ({montant_affiche})")
                        details_calculs.append(f"  > Sans période (Date: {depense.date}) -> Lissage global")
                        details_calculs.append(f"  > Calcul : {part_theorique:.2f}€ x Ratio {ratio_temps:.4f} = {part_reelle:.2f}€")

                    total_part_locataire += part_reelle
                    if depense.est_une_taxe:
                        part_taxes += part_reelle

                    # Vérifier saut de page
                    y = self._check_and_new_page(y)

                    libelle_aff = f"{depense.libelle} ({cle.nom})"
                    if depense.date_debut and depense.date_fin:
                        libelle_aff += f" [{depense.date_debut.strftime('%d/%m')} au {depense.date_fin.strftime('%d/%m')}]"

                    self.p.drawString(2*cm, y, libelle_aff[:75])
                    self.p.drawString(12*cm, y, format_euro(base))
                    self.p.drawString(16*cm, y, format_euro(part_reelle))
                    y -= 0.6*cm

        # CONSOMMATIONS
        consommations = Consommation.objects.filter(
            Q(local=self.bail.local) &
            (
                Q(date_releve__range=[date_debut, date_fin]) |
                Q(date_debut__lte=date_fin, date_releve__gte=date_debut)
            )
        ).select_related('cle_repartition').exclude(cle_repartition__in=cles_eau).distinct()

        details_calculs.append("")
        details_calculs.append("--- DÉTAIL CONSOMMATIONS ---")

        # Eau au compteur réel : m³ du local (et reste du compteur général pour le
        # local qui le paie) x prix réel du m³ de la période, d'après les factures.
        for cle in cles_eau:
            calcul = eau.CalculEau(cle, date_debut, date_fin, hors_taxe=tva_bail)
            details_calculs.append(
                f"[Eau] {cle.nom} : {len(calcul.factures)} facture(s), compteur général "
                f"{calcul.volume_general:.2f} m3 pour {format_euro(calcul.cout_total)} "
                f"-> prix réel {calcul.prix_affiche()} €/m3"
                + (" (prix fixe de la clé)" if calcul.prix_fixe else ""))
            details_calculs.append(f"  > Présence comptée : du {debut_occup} au {fin_occup}")
            for alerte in calcul.alertes:
                details_calculs.append(f"  > ATTENTION : {alerte}")
                logger.warning("%s - %s", self.bail, alerte)
            if debut_occup > fin_occup:
                continue
            for libelle, m3, montant in calcul.part_du_local(self.bail.local, debut_occup, fin_occup):
                if montant is None:
                    details_calculs.append(f"  > {libelle} : {m3} m3 NON FACTURE (prix du m3 inconnu)")
                    continue
                details_calculs.append(f"  > {libelle} : {m3} m3 x {calcul.prix_affiche()} = {format_euro(montant)}")
                total_part_locataire += montant
                y = self._check_and_new_page(y)
                self.p.drawString(2*cm, y, f"{libelle} : {_nombre_fr(m3)} m³"[:75])
                self.p.drawString(12*cm, y, f"{_nombre_fr(calcul.prix_affiche())} €/m³")
                self.p.drawString(16*cm, y, format_euro(montant))
                y -= 0.6*cm

        for conso in consommations:
            cle = conso.cle_repartition
            if not cle.prix_unitaire:
                # Sans prix unitaire, la consommation ne peut pas être valorisée :
                # on le dit explicitement au lieu de l'omettre en silence.
                avertissement = (
                    f"[Conso] {cle.nom} : releve de {conso.quantite} NON FACTURE "
                    f"(aucun prix unitaire defini sur la cle de repartition)."
                )
                details_calculs.append(avertissement)
                logger.warning("%s - %s", self.bail, avertissement)
                continue

            quantite_reelle = Decimal(conso.quantite)
            montant_exact = quantite_reelle * cle.prix_unitaire

            if conso.date_debut:
                duree_conso = (conso.date_releve - conso.date_debut).days + 1
                if duree_conso <= 0:
                    duree_conso = 1

                # Jours du relevé dans la régularisation ET pendant la présence du locataire
                start_inter = max(conso.date_debut, date_debut, debut_occup)
                end_inter = min(conso.date_releve, date_fin, fin_occup)

                nb_jours_conso = 0
                if start_inter <= end_inter:
                    nb_jours_conso = (end_inter - start_inter).days + 1

                # Une seule division pour le montant (numérateur exact)
                montant_exact = (conso.quantite * nb_jours_conso * cle.prix_unitaire) / duree_conso
                quantite_reelle = (
                    quantite_reelle * Decimal(nb_jours_conso) / Decimal(duree_conso)
                )

                details_calculs.append(f"[Conso] {cle.nom} (Relevé: {conso.quantite})")
                details_calculs.append(f"  > Période relevé : {conso.date_debut} au {conso.date_releve} ({duree_conso} jours)")
                details_calculs.append(f"  > Jours dans la régularisation et la présence : {nb_jours_conso}")
                details_calculs.append(f"  > Qté retenue : {conso.quantite:.2f} x ({nb_jours_conso}/{duree_conso}) = {quantite_reelle:.2f}")
            else:
                # Relevé sans date de début : impossible de l'étaler. Il n'est compté que si
                # le locataire était présent le jour du relevé.
                if not (debut_occup <= conso.date_releve <= fin_occup):
                    details_calculs.append(
                        f"[Conso] {cle.nom} (Relevé du {conso.date_releve}: {conso.quantite}) - hors présence, non compté")
                    continue
                details_calculs.append(
                    f"[Conso] {cle.nom} (Relevé: {conso.quantite}) - 100% retenu "
                    "(pas de date de début : indiquer la date du relevé précédent pour un prorata)")

            montant_conso = montant_exact.quantize(CENTIME, rounding=ROUND_HALF_UP)
            total_part_locataire += montant_conso

            y = self._check_and_new_page(y)

            libelle_conso = f"{cle.nom} (Relevé: {conso.quantite})"
            if conso.date_debut:
                libelle_conso += f" [Prorata: {quantite_reelle:.2f}]"

            self.p.drawString(2*cm, y, libelle_conso[:75])
            self.p.drawString(12*cm, y, f"PU: {format_euro(cle.prix_unitaire)}")
            self.p.drawString(16*cm, y, format_euro(montant_conso))
            y -= 0.6*cm

        # AJUSTEMENTS
        ajustements = Ajustement.objects.filter(bail=self.bail, date__range=[date_debut, date_fin])
        for ajustement in ajustements:
            total_part_locataire += ajustement.montant

            y = self._check_and_new_page(y)

            self.p.drawString(2*cm, y, f"Ajustement : {ajustement.libelle}"[:75])
            self.p.drawString(12*cm, y, "-")
            self.p.drawString(16*cm, y, format_euro(ajustement.montant))
            y -= 0.6*cm

        # BILAN
        y -= 0.8*cm
        y = self._check_and_new_page(y, min_height=8*cm)

        self.p.setFont("Helvetica-Bold", 11)
        intitule_reel = "TOTAL DÉPENSES RÉELLES HT" if tva_bail else "TOTAL DÉPENSES RÉELLES"
        self.p.drawString(10*cm, y, f"{intitule_reel} : {format_euro(total_part_locataire)}")

        # Provisions (calculées par BailCalculator)
        details_calculs.append("")
        details_calculs.append("--- PROVISIONS SUR CHARGES ---")
        details_calculs.extend(details_provisions)
        if provisions_taxes:
            details_calculs.append("")
            details_calculs.append("--- PROVISIONS SUR TAXES ---")
            details_calculs.extend(details_taxes)
            details_calculs.append(
                "  > À vérifier : les taxes refacturées de la période (taxe foncière, TEOM...)"
            )
            details_calculs.append(
                "    doivent figurer dans les dépenses ci-dessus, sinon le locataire est remboursé à tort."
            )

        y -= 1*cm
        if provisions_taxes:
            self.p.setFont("Helvetica", 10)
            self.p.drawString(10*cm, y, f"Provisions sur charges : -{format_euro(provisions_charges)}")
            y -= 0.6*cm
            self.p.drawString(10*cm, y, f"Provisions sur taxes : -{format_euro(provisions_taxes)}")
            y -= 0.8*cm
            self.p.setFont("Helvetica-Bold", 11)
        self.p.drawString(10*cm, y, f"PROVISIONS VERSÉES : -{format_euro(total_provisions)}")

        montant_tva = Decimal('0')
        if tva_bail:
            # Charges : solde HT + TVA ; taxes (taxe foncière...) : solde sans TVA
            solde_charges = (total_part_locataire - part_taxes) - provisions_charges
            solde_taxes = part_taxes - provisions_taxes
            montant_tva = (solde_charges * self.bail.taux_tva / 100).quantize(CENTIME, rounding=ROUND_HALF_UP)
            solde = solde_charges + montant_tva + solde_taxes
            details_calculs.append("")
            details_calculs.append("--- TVA (bail soumis à la TVA) ---")
            details_calculs.append(f"Solde des charges HT : {format_euro(solde_charges)} ; "
                                   f"TVA {_taux(self.bail.taux_tva)} % : {format_euro(montant_tva)}")
            details_calculs.append(f"Solde des taxes (sans TVA) : {format_euro(solde_taxes)}")
            if sans_tva_connue:
                details_calculs.append(
                    f"  > ATTENTION : TVA non indiquée pour {len(sans_tva_connue)} facture(s), comptées TTC : "
                    + ", ".join(sans_tva_connue)[:150])
            self.p.setFont("Helvetica", 10)
            y -= 0.8*cm
            self.p.drawString(10*cm, y, f"Solde des charges HT : {format_euro(solde_charges)}")
            y -= 0.6*cm
            self.p.drawString(10*cm, y, f"TVA {_taux(self.bail.taux_tva)} % sur les charges : {format_euro(montant_tva)}")
            y -= 0.6*cm
            self.p.drawString(10*cm, y, f"Solde des taxes (sans TVA) : {format_euro(solde_taxes)}")
        else:
            solde = total_part_locataire - total_provisions
        # Montants du décompte, lisibles après la génération (connecteur Claude).
        self.resultat_regularisation = {
            'total_reel': total_part_locataire.quantize(CENTIME, rounding=ROUND_HALF_UP),
            'provisions': total_provisions.quantize(CENTIME, rounding=ROUND_HALF_UP),
            'provisions_charges': provisions_charges.quantize(CENTIME, rounding=ROUND_HALF_UP),
            'provisions_taxes': provisions_taxes.quantize(CENTIME, rounding=ROUND_HALF_UP),
            'tva': montant_tva,
            'solde': solde.quantize(CENTIME, rounding=ROUND_HALF_UP),
            'avertissements': avertissements,
        }
        y -= 1.5*cm
        self.p.setFont("Helvetica-Bold", 14)
        if solde > 0:
            self.p.drawString(2*cm, y, f"RESTE À PAYER : {format_euro(solde)}")
        else:
            self.p.drawString(2*cm, y, f"TROP PERÇU (À REMBOURSER) : {format_euro(abs(solde))}")

        # HISTORISATION
        if enregistrer_historique:
            # Rejouer le meme decompte met a jour la ligne existante au lieu
            # d'empiler un doublon dans l'historique du bail.
            ancienne = Regularisation.objects.filter(
                bail=self.bail, date_debut=date_debut, date_fin=date_fin).first()
            regularisation, cree = Regularisation.objects.update_or_create(
                bail=self.bail,
                date_debut=date_debut,
                date_fin=date_fin,
                defaults={
                    'montant_reel': total_part_locataire,
                    'montant_provisions': total_provisions,
                    'solde': solde,
                    'montant_tva': montant_tva,
                },
            )
            # Décompte déjà réglé dont le solde change : on garde la trace de l'ancien
            # montant, pour que le complément (ou le trop-perçu) ne soit pas oublié.
            self.solde_regle_modifie = None
            if ancienne and ancienne.payee and ancienne.solde != regularisation.solde:
                self.solde_regle_modifie = (ancienne.solde, regularisation.solde)
                regularisation.notes = (
                    (regularisation.notes + "\n" if regularisation.notes else "")
                    + f"Recalculée le {timezone.localdate():%d/%m/%Y} alors qu'elle était marquée payée : "
                      f"ancien solde {format_euro(ancienne.solde)}, nouveau solde {format_euro(regularisation.solde)} "
                      f"(écart à régler : {format_euro(regularisation.solde - ancienne.solde)}).")
                regularisation.save(update_fields=['notes'])
            regularisation.full_clean(exclude=['bail'])
            logger.info(
                "Régularisation %s en base : solde=%s",
                "créée" if cree else "mise à jour", solde,
            )

        # PAGE ANNEXE (DÉTAILS CALCULS)
        self.p.showPage()
        self.p.setFont("Helvetica-Bold", 14)
        self.p.drawString(2*cm, 28*cm, "ANNEXE : DÉTAIL DES CALCULS (ADMINISTRATEUR)")
        self.p.setFont("Courier", 9)
        y_annex = 27*cm

        import textwrap
        for texte in details_calculs:
            # Une ligne trop longue passe à la ligne au lieu de sortir de la page
            for line in (textwrap.wrap(texte, width=98, subsequent_indent="      ") or [""]):
                self.p.drawString(2*cm, y_annex, line)
                y_annex -= 0.5*cm
                if y_annex < 2*cm:
                    self.p.showPage()
                    self.p.setFont("Courier", 9)
                    y_annex = 28*cm

        self.p.showPage()
        self.p.save()

        pdf_content = buffer.getvalue()
        buffer.close()

        logger.info(f"Régularisation générée : {len(pdf_content)} bytes, solde={solde}")
        return pdf_content

    def generer_solde_tout_compte(self, date_sortie, statut_loyer, montant_retenues=0, desc_retenues=""):
        """
        Génère l'arrêté de compte de fin de bail (Solde de tout compte).

        Args:
            date_sortie (date): Date de sortie du locataire
            statut_loyer (str): 'NON_PAYE' ou 'PAYE_TOTAL'
            montant_retenues (float): Montant des retenues sur dépôt de garantie
            desc_retenues (str): Description des retenues

        Returns:
            bytes: Contenu du PDF généré
        """
        from io import BytesIO

        logger.info(f"Génération solde tout compte pour {self.bail}, date sortie={date_sortie}")

        # Convertir en date si string
        if isinstance(date_sortie, str):
            date_sortie = datetime.strptime(date_sortie, '%Y-%m-%d').date()

        # DERNIÈRE PÉRIODE DE PAIEMENT : celle qui contient la date de sortie (mois, ou
        # trimestre compté depuis l'entrée), calculée comme les quittances : loyer,
        # charges, taxes et TVA, au prorata des jours jusqu'à la sortie.
        from copy import copy
        from .calculators import BailCalculator

        debut_periode = BailCalculator.debut_periode_paiement(self.bail, date_sortie)
        bail_complet, bail_sorti = copy(self.bail), copy(self.bail)
        bail_complet.date_fin = None          # ce qu'une quittance de toute la période demande
        bail_sorti.date_fin = date_sortie     # ce qui est dû jusqu'au jour de la sortie
        complet = BailCalculator.calculer_montants_periode(bail_complet, debut_periode)
        du = BailCalculator.calculer_montants_periode(bail_sorti, debut_periode)
        detail_du = (f"loyer {format_euro(du['loyer_hc'])} + charges {format_euro(du['charges'])}"
                     + (f" + taxes {format_euro(du['taxes'])}" if du['taxes'] else "")
                     + (f" + TVA {format_euro(du['montant_tva'])}" if du['montant_tva'] else ""))
        periode = f"du {du['debut'].strftime('%d/%m')} au {du['fin'].strftime('%d/%m/%Y')}"

        # Impact financier de la dernière période
        if statut_loyer == "NON_PAYE":
            impact_loyer = -du['total']
            lbl_loyer = f"Dû {periode} ({du['nb_jours_dus']}/{du['nb_jours_periode']} j)"
        else:
            impact_loyer = complet['total'] - du['total']
            lbl_loyer = (f"Trop-perçu : période payée jusqu'au {complet['fin'].strftime('%d/%m/%Y')}, "
                         f"sortie le {date_sortie.strftime('%d/%m')}")

        # C. Calcul Final
        depot = self.bail.depot_garantie
        solde_final = depot + impact_loyer - Decimal(str(montant_retenues or 0))
        self.resultat_solde = {
            'periode_du': du['debut'], 'periode_au': complet['fin'], 'du_jusqu_a_la_sortie': du['total'],
            'periode_complete': complet['total'], 'impact_derniere_periode': impact_loyer,
            'depot_garantie': depot, 'solde': solde_final,
        }

        # GÉNÉRATION PDF
        buffer = BytesIO()
        self.p = canvas.Canvas(buffer, pagesize=A4)

        # EN-TÊTE
        sous_titre = f"Arrêté au {self._format_date(date_sortie)}"
        self._draw_header_standard("SOLDE DE TOUT COMPTE", sous_titre)

        # CADRES BAILLEUR / LOCATAIRE
        self._draw_bailleur_locataire_boxes()

        # TABLEAU DE CALCUL
        y = 19*cm
        self.p.setFont("Helvetica-Bold", 12)
        self.p.drawString(2*cm, y, "DÉTAIL DU COMPTE")
        y -= 1*cm

        def draw_line(label, amount, is_total=False):
            nonlocal y
            if is_total:
                self.p.setFont("Helvetica-Bold", 12)
                self.p.setStrokeColor(colors.black)
                self.p.line(2*cm, y+0.5*cm, 19*cm, y+0.5*cm)
            else:
                self.p.setFont("Helvetica", 11)

            self.p.drawString(2*cm, y, label)
            self.p.drawRightString(19*cm, y, format_euro(amount))
            y -= 1*cm

        draw_line("Crédit : Dépôt de garantie initial", depot)
        draw_line(lbl_loyer[:70], impact_loyer)
        self.p.setFont("Helvetica-Oblique", 8)
        self.p.drawString(3*cm, y+0.6*cm, f"(Dû {periode} : {detail_du})"[:120])

        if montant_retenues > 0:
            draw_line("Débit : Retenues / Dégradations", -montant_retenues)
            # Description
            self.p.setFont("Helvetica-Oblique", 9)
            self.p.drawString(3*cm, y+0.6*cm, f"({desc_retenues})")

        y -= 1*cm
        draw_line("SOLDE À RESTITUER AU LOCATAIRE", solde_final, is_total=True)

        self.p.showPage()
        self.p.save()

        pdf_content = buffer.getvalue()
        buffer.close()

        logger.info(f"Solde tout compte généré : {len(pdf_content)} bytes, solde={solde_final}")
        return pdf_content

    def generer_revision_loyer(self, nouvel_indice, nouveau_trimestre, date_application, ancien_indice=None):
        """
        Génère le courrier de révision de loyer (IRL/ILC).

        Note: Cette méthode génère UNIQUEMENT le courrier PDF.
        La mise à jour du bail (création de tarification) doit être faite séparément via l'assistant.

        Args:
            nouvel_indice (float): Nouvel indice IRL/ILC
            nouveau_trimestre (str): Trimestre du nouvel indice (ex: "T1 2024")
            date_application (date): Date d'application de la révision
            ancien_indice (float): Ancien indice (si None, celui du tarif en vigueur
                la veille de la date d'application)

        Returns:
            bytes: Contenu du PDF généré

        Raises:
            ValueError: aucune tarification avant la date d'application, ou indice manquant.
        """
        from io import BytesIO

        logger.info(f"Génération révision loyer pour {self.bail}, indice={nouvel_indice}")

        # Convertir en date si string
        if isinstance(date_application, str):
            date_application = datetime.strptime(date_application, '%Y-%m-%d').date()

        # Le calcul part du loyer en vigueur la veille de la date d'application,
        # jamais du loyer « actuel » (qui peut déjà être le loyer révisé).
        from .calculators import BailCalculator
        revision = BailCalculator.calculer_revision_irl(
            self.bail, nouvel_indice, ancien_indice, date_application
        )
        ancien_indice = revision['ancien_indice']
        nouvel_indice = revision['nouvel_indice']
        nouveau_loyer = revision['nouveau_loyer']
        ancien_trimestre = revision['tarif_reference'].trimestre_reference or "?"

        # GÉNÉRATION PDF
        buffer = BytesIO()
        self.p = canvas.Canvas(buffer, pagesize=A4)

        # En-tête simplifié (style lettre)
        self.p.setFont("Helvetica-Bold", 12)
        self.p.drawString(2*cm, 26*cm, "BAILLEUR :")
        self.p.setFont("Helvetica", 12)
        proprio = self.bail.local.immeuble.proprietaire
        if proprio:
            self.p.drawString(2*cm, 25.5*cm, proprio.nom)
            self.p.drawString(2*cm, 25*cm, f"{proprio.adresse} {proprio.code_postal} {proprio.ville}")

        self.p.setFont("Helvetica-Bold", 12)
        self.p.drawString(12*cm, 26*cm, "LOCATAIRE :")
        self.p.setFont("Helvetica", 12)
        occupant = self.bail.occupants.filter(role='LOCATAIRE').first()
        if occupant:
            self.p.drawString(12*cm, 25.5*cm, f"{occupant.nom} {occupant.prenom}")
        self.p.drawString(12*cm, 25*cm, self.bail.local.immeuble.adresse)

        self.p.setFont("Helvetica-Bold", 14)
        self.p.drawCentredString(10.5*cm, 22*cm, "OBJET : RÉVISION DU LOYER")

        # Corps de la lettre
        self.p.setFont("Helvetica", 11)
        text_y = 20*cm

        self.p.drawString(2*cm, text_y, f"Fait à {self.bail.local.immeuble.ville}, le {timezone.localdate().strftime('%d/%m/%Y')}")
        text_y -= 2*cm

        self.p.drawString(2*cm, text_y, "Madame, Monsieur,")
        text_y -= 1*cm
        self.p.drawString(2*cm, text_y, "Conformément à la clause d'indexation inscrite dans votre bail, je vous informe")
        text_y -= 0.5*cm
        self.p.drawString(2*cm, text_y, f"que votre loyer est révisé à compter du {date_application.strftime('%d/%m/%Y')}.")
        text_y -= 1.5*cm

        self.p.drawString(2*cm, text_y, f"Ancien loyer hors charges : {format_euro(revision['ancien_loyer'])}")
        text_y -= 0.5*cm
        self.p.drawString(2*cm, text_y, f"Ancien indice : {ancien_indice} ({ancien_trimestre})")
        text_y -= 0.5*cm
        self.p.drawString(2*cm, text_y, f"Nouvel indice : {nouvel_indice} ({nouveau_trimestre})")
        text_y -= 1.5*cm

        self.p.setFont("Helvetica-Bold", 12)
        self.p.drawString(2*cm, text_y, f"Nouveau Loyer Hors Charges : {format_euro(nouveau_loyer)}")

        self.p.showPage()
        self.p.save()

        pdf_content = buffer.getvalue()
        buffer.close()

        logger.info(f"Révision loyer générée : {len(pdf_content)} bytes, nouveau_loyer={nouveau_loyer}")
        return pdf_content


def generer_zip_quittances(immeuble, debut_mois):
    """
    Quittances d'un mois pour tous les baux d'un immeuble, dans une archive ZIP.

    - Bail mensuel : une quittance s'il couvre au moins un jour du mois.
    - Bail trimestriel : seulement si un trimestre du bail commence ce mois-là
      (les trimestres partent du mois d'entrée du locataire).
    - Un bail désactivé sans date de sortie (bail annulé) est ignoré.
    Les baux qui ne peuvent pas être quittancés (tarif manquant...) sont listés
    dans ERREURS.txt au lieu de bloquer les autres.

    Args:
        immeuble: Immeuble (idéalement avec prefetch locaux__baux__tarifications)
        debut_mois (date): un jour quelconque du mois voulu

    Returns:
        tuple: (contenu du zip en bytes, nombre de quittances, liste d'erreurs)
    """
    import re
    import zipfile
    from io import BytesIO
    from .exceptions import InvalidPeriodError, TarificationNotFoundError

    debut_mois = debut_mois.replace(day=1)
    fin_mois = debut_mois.replace(day=calendar.monthrange(debut_mois.year, debut_mois.month)[1])

    def nom_sur(texte):
        return re.sub(r'[^A-Za-z0-9._-]', '_', str(texte))[:40] or 'Inconnu'

    buffer = BytesIO()
    nb_quittances = 0
    erreurs = []
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for local in immeuble.locaux.all():
            for bail in local.baux.all():
                couvre_le_mois = bail.date_debut <= fin_mois and (
                    bail.date_fin is None or bail.date_fin >= debut_mois
                )
                annule = not bail.actif and bail.date_fin is None
                if not couvre_le_mois or annule:
                    continue
                if bail.frequence_paiement == 'TRIMESTRIEL':
                    ecart = (debut_mois.year * 12 + debut_mois.month) - (
                        bail.date_debut.year * 12 + bail.date_debut.month
                    )
                    if ecart % 3:
                        continue
                try:
                    pdf = PDFGenerator(bail).generer_quittance([debut_mois])
                except (TarificationNotFoundError, InvalidPeriodError) as erreur:
                    erreurs.append(f"Porte {local.numero_porte} : {erreur}")
                    continue
                locataire = next(
                    (o for o in bail.occupants.all() if o.role == 'LOCATAIRE'), None
                )
                nom = (
                    f"Quittance_{nom_sur(locataire.nom.upper() if locataire else 'Inconnu')}_"
                    f"{nom_sur(local.numero_porte)}_{debut_mois.strftime('%Y-%m')}.pdf"
                )
                archive.writestr(nom, pdf)
                nb_quittances += 1
        if erreurs:
            archive.writestr('ERREURS.txt', "\n".join(erreurs) + "\n")

    return buffer.getvalue(), nb_quittances, erreurs

