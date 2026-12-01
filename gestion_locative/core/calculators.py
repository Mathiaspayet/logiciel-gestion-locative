"""
Calculateurs pour les opérations complexes de gestion locative.
"""
import calendar
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import logging

from dateutil.relativedelta import relativedelta

logger = logging.getLogger(__name__)


class BailCalculator:
    """Classe utilitaire pour les calculs liés aux baux."""

    @staticmethod
    def calculer_provisions_mensuelles(bail, date_debut, date_fin, champ='charges'):
        """
        Calcule les provisions de charges versées sur une période, avec les tarifs historiques.

        Le calcul suit les périodes de paiement du bail, comme les quittances : le
        montant « charges » d'une tarification est celui d'une période complète,
        c'est-à-dire d'un mois pour un bail mensuel et d'un TRIMESTRE pour un bail
        trimestriel (trimestres comptés depuis le mois d'entrée). Une période
        coupée (entrée, sortie, révision en cours de période, ou trimestre à
        cheval sur deux années de régularisation) est comptée au prorata des
        jours couverts.

        champ='taxes' calcule de la même façon les provisions sur taxes (taxe
        foncière, TEOM... refacturées au locataire), elles aussi régularisées.

        Args:
            bail: Instance de Bail
            date_debut: Date de début de la période
            date_fin: Date de fin de la période
            champ: 'charges' (par défaut) ou 'taxes'

        Returns:
            tuple: (total_provisions, details_list)
                - total_provisions (Decimal): Montant total des provisions
                - details_list (list): Liste des calculs détaillés par segment
        """
        from .exceptions import TarificationNotFoundError

        if champ not in ('charges', 'taxes'):
            raise ValueError(f"champ inconnu : {champ}")
        prefixe = '[Taxes] ' if champ == 'taxes' else ''
        total_provisions = Decimal('0')
        details = []
        trimestriel = bail.frequence_paiement == 'TRIMESTRIEL'
        pas = relativedelta(months=3 if trimestriel else 1)

        logger.info(f"Calcul provisions pour {bail} du {date_debut} au {date_fin}")

        # Intersection avec les dates du bail
        start_date = max(date_debut, bail.date_debut)
        end_date = date_fin if not bail.date_fin else min(date_fin, bail.date_fin)

        if start_date > end_date:
            logger.warning(f"Période invalide pour {bail}: start > end")
            return Decimal('0'), ["Aucune période de présence"]

        # Périodes de paiement : mois, ou trimestres comptés depuis le mois d'entrée.
        curr = date(bail.date_debut.year, bail.date_debut.month, 1)

        while curr <= end_date:
            fin_periode = curr + pas - timedelta(days=1)
            nb_jours_periode = (fin_periode - curr).days + 1

            # Intersection avec occupation
            p_start = max(curr, start_date)
            p_end = min(fin_periode, end_date)

            if p_start <= p_end:
                if trimestriel:
                    libelle = f"Trimestre {curr.strftime('%m/%Y')}-{fin_periode.strftime('%m/%Y')}"
                    complet = "Trimestre complet"
                else:
                    libelle = curr.strftime('%m/%Y')
                    complet = "Mois complet"
                jours_couverts = 0

                for tarif in bail.get_tarifications_for_period(p_start, p_end):
                    montant_tarif = getattr(tarif, champ)
                    seg_start = max(p_start, tarif.date_debut)
                    seg_end = min(p_end, tarif.date_fin) if tarif.date_fin else p_end

                    if seg_start > seg_end:
                        continue

                    nb_jours_segment = (seg_end - seg_start).days + 1
                    jours_couverts += nb_jours_segment

                    if nb_jours_segment == nb_jours_periode:
                        montant_segment = montant_tarif
                        detail = (
                            f"{prefixe}{libelle} : {complet} ({montant_tarif}€) "
                            f"-> {montant_segment:.2f}€"
                        )
                    else:
                        montant_segment = (
                            montant_tarif * Decimal(nb_jours_segment) / Decimal(nb_jours_periode)
                        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        detail = (
                            f"{prefixe}{libelle} : Partiel {nb_jours_segment}/{nb_jours_periode}j "
                            f"du {seg_start.strftime('%d/%m')} au {seg_end.strftime('%d/%m')} "
                            f"({montant_tarif}€) -> {montant_segment:.2f}€"
                        )

                    details.append(detail)
                    total_provisions += montant_segment
                    logger.debug(f"  {detail}")

                nb_jours_presence = (p_end - p_start).days + 1
                if jours_couverts == 0:
                    # Aucune tarification ne couvre cette période de présence : le
                    # décompte serait faux, on refuse de le produire.
                    raise TarificationNotFoundError(p_start, bail)
                if jours_couverts < nb_jours_presence:
                    manquants = nb_jours_presence - jours_couverts
                    avertissement = (
                        f"{prefixe}{libelle} : ATTENTION, {manquants} jour(s) de présence "
                        f"sans tarification, non facturés."
                    )
                    details.append(avertissement)
                    logger.warning(f"{bail} - {avertissement}")

            curr += pas

        logger.info(f"Total provisions calculées: {total_provisions:.2f}€")
        return total_provisions, details

    @staticmethod
    def calculer_revision_irl(bail, nouvel_indice, ancien_indice=None, date_application=None):
        """
        Calcule le nouveau loyer après révision IRL/ILC.

        Le loyer de départ est celui en vigueur la veille de la date d'application
        (et non le loyer « actuel ») : une fois la nouvelle tarification
        enregistrée, le loyer actuel est déjà le loyer révisé, et repartir de lui
        appliquerait l'indexation deux fois.

        Args:
            bail: Instance de Bail
            nouvel_indice: Nouvel indice IRL/ILC (Decimal, str ou float)
            ancien_indice: Ancien indice. Si None, celui de la tarification de départ.
            date_application (date): Date d'effet de la révision. Si None, aujourd'hui.

        Returns:
            dict: ancien_loyer, nouveau_loyer, variation_pct, ancien_indice,
                  nouvel_indice, tarif_reference

        Raises:
            ValueError: pas de tarification de départ, ou indice manquant / nul.
        """
        if date_application is None:
            from django.utils import timezone
            date_application = timezone.localdate()

        tarif_reference = bail.get_tarification_avant(date_application)
        if not tarif_reference:
            raise ValueError(
                "Aucune tarification n'est en vigueur avant le "
                f"{date_application.strftime('%d/%m/%Y')} : impossible de calculer la révision."
            )

        if ancien_indice is None:
            ancien_indice = tarif_reference.indice_reference
        if not ancien_indice or Decimal(str(ancien_indice)) <= 0:
            raise ValueError(
                "L'indice de référence de la tarification en cours n'est pas renseigné."
            )

        ancien_indice = Decimal(str(ancien_indice))
        nouvel_indice = Decimal(str(nouvel_indice))
        if nouvel_indice <= 0:
            raise ValueError("Le nouvel indice doit être strictement positif.")

        ancien_loyer = tarif_reference.loyer_hc
        nouveau_loyer = (ancien_loyer * nouvel_indice / ancien_indice).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        variation_pct = (
            float((nouveau_loyer - ancien_loyer) / ancien_loyer * 100) if ancien_loyer else 0.0
        )

        logger.info(f"Révision IRL {bail}: {ancien_loyer}€ -> {nouveau_loyer}€ ({variation_pct:+.2f}%)")

        return {
            'ancien_loyer': ancien_loyer,
            'nouveau_loyer': nouveau_loyer,
            'variation_pct': variation_pct,
            'ancien_indice': ancien_indice,
            'nouvel_indice': nouvel_indice,
            'tarif_reference': tarif_reference,
        }

    @staticmethod
    def fin_periode_paiement(bail, debut_periode):
        """Dernier jour de la période de paiement (mois ou trimestre) qui commence à debut_periode."""
        mois = 3 if bail.frequence_paiement == 'TRIMESTRIEL' else 1
        return debut_periode + relativedelta(months=mois) - timedelta(days=1)

    @staticmethod
    def calculer_montants_periode(bail, debut_periode, fin_periode=None):
        """
        Montants dus pour une période de paiement (quittance, avis d'échéance).

        Le montant de chaque tarification est celui d'une période complète. Il est
        proratisé au nombre de jours réellement couverts :
          - mois (ou trimestre) d'entrée ou de sortie du locataire ;
          - révision de loyer qui prend effet en cours de période.

        Args:
            bail: Instance de Bail
            debut_periode (date): Premier jour de la période de paiement
            fin_periode (date): Dernier jour. Si None, déduit de la fréquence du bail.

        Returns:
            dict: debut, fin (bornes réellement dues), nb_jours_dus, nb_jours_periode,
                  loyer_hc, charges, taxes, montant_tva, total, segments, est_prorata

        Raises:
            InvalidPeriodError: la période est entièrement hors des dates du bail.
            TarificationNotFoundError: un jour dû n'est couvert par aucune tarification.
        """
        from .exceptions import InvalidPeriodError, TarificationNotFoundError

        if fin_periode is None:
            fin_periode = BailCalculator.fin_periode_paiement(bail, debut_periode)

        debut = max(debut_periode, bail.date_debut)
        fin = min(fin_periode, bail.date_fin) if bail.date_fin else fin_periode
        if debut > fin:
            fin_bail = bail.date_fin.strftime('%d/%m/%Y') if bail.date_fin else '...'
            raise InvalidPeriodError(
                f"La période du {debut_periode.strftime('%d/%m/%Y')} au "
                f"{fin_periode.strftime('%d/%m/%Y')} est en dehors du bail "
                f"(du {bail.date_debut.strftime('%d/%m/%Y')} au {fin_bail})."
            )

        nb_jours_periode = (fin_periode - debut_periode).days + 1
        loyer = charges = taxes = Decimal('0')
        segments = []
        prochain_jour_attendu = debut

        for tarif in bail.get_tarifications_for_period(debut, fin):  # ordre chronologique
            seg_debut = max(debut, tarif.date_debut)
            seg_fin = min(fin, tarif.date_fin) if tarif.date_fin else fin
            if seg_debut > seg_fin:
                continue
            if seg_debut > prochain_jour_attendu:
                # Trou dans l'historique des tarifs : on refuse plutôt que de
                # produire un document faux.
                raise TarificationNotFoundError(prochain_jour_attendu, bail)

            nb_jours = (seg_fin - seg_debut).days + 1
            ratio = Decimal(nb_jours) / Decimal(nb_jours_periode)
            loyer += tarif.loyer_hc * ratio
            charges += tarif.charges * ratio
            taxes += tarif.taxes * ratio
            segments.append({'tarif': tarif, 'debut': seg_debut, 'fin': seg_fin, 'nb_jours': nb_jours})
            prochain_jour_attendu = seg_fin + timedelta(days=1)

        if prochain_jour_attendu <= fin:
            raise TarificationNotFoundError(prochain_jour_attendu, bail)

        centime = Decimal('0.01')
        loyer = loyer.quantize(centime, rounding=ROUND_HALF_UP)
        charges = charges.quantize(centime, rounding=ROUND_HALF_UP)
        taxes = taxes.quantize(centime, rounding=ROUND_HALF_UP)
        montant_tva = Decimal('0')
        if bail.soumis_tva:
            montant_tva = ((loyer + charges) * bail.taux_tva / 100).quantize(
                centime, rounding=ROUND_HALF_UP
            )

        nb_jours_dus = (fin - debut).days + 1
        return {
            'debut': debut,
            'fin': fin,
            'nb_jours_dus': nb_jours_dus,
            'nb_jours_periode': nb_jours_periode,
            'loyer_hc': loyer,
            'charges': charges,
            'taxes': taxes,
            'montant_tva': montant_tva,
            'total': loyer + charges + taxes + montant_tva,
            'segments': segments,
            'est_prorata': nb_jours_dus < nb_jours_periode or len(segments) > 1,
        }

    @staticmethod
    def calculer_prorata_loyer(bail, date_debut, date_fin, tarif=None):
        """
        Calcule le loyer au prorata temporis pour une période donnée.

        Args:
            bail: Instance de Bail
            date_debut: Date de début
            date_fin: Date de fin
            tarif: Tarification à utiliser (si None, utilise tarif à date_debut)

        Returns:
            dict: {
                'montant_periode': Decimal,
                'nb_jours_periode': int,
                'nb_jours_presence': int,
                'loyer_prorata': Decimal
            }
        """
        from .exceptions import TarificationNotFoundError

        if tarif is None:
            tarif = bail.get_tarification_at(date_debut)

        if not tarif:
            raise TarificationNotFoundError(date_debut, bail)

        # Déterminer la période de facturation (mois ou trimestre)
        if bail.frequence_paiement == 'TRIMESTRIEL':
            # Début du trimestre
            mois_debut_trim = ((date_debut.month - 1) // 3) * 3 + 1
            debut_periode = date(date_debut.year, mois_debut_trim, 1)

            # Fin du trimestre
            m_fin = mois_debut_trim + 2
            y_fin = date_debut.year
            if m_fin > 12:
                m_fin -= 12
                y_fin += 1
            last_day = calendar.monthrange(y_fin, m_fin)[1]
            fin_periode = date(y_fin, m_fin, last_day)
        else:
            # Mensuel
            debut_periode = date(date_debut.year, date_debut.month, 1)
            last_day = calendar.monthrange(date_debut.year, date_debut.month)[1]
            fin_periode = date(date_debut.year, date_debut.month, last_day)

        nb_jours_periode = (fin_periode - debut_periode).days + 1
        nb_jours_presence = (date_fin - date_debut).days + 1

        montant_periode = tarif.loyer_hc
        loyer_prorata = Decimal(montant_periode) * Decimal(nb_jours_presence) / Decimal(nb_jours_periode)
        loyer_prorata = loyer_prorata.quantize(Decimal('0.01'))

        logger.debug(f"Prorata loyer {bail}: {nb_jours_presence}/{nb_jours_periode}j = {loyer_prorata}€")

        return {
            'montant_periode': montant_periode,
            'nb_jours_periode': nb_jours_periode,
            'nb_jours_presence': nb_jours_presence,
            'loyer_prorata': loyer_prorata
        }

    @staticmethod
    def verifier_continuite_tarifications(bail):
        """
        Vérifie qu'il n'y a pas de trous dans les tarifications d'un bail.

        Args:
            bail: Instance de Bail

        Returns:
            tuple: (is_continuous, gaps_list)
                - is_continuous (bool): True si continu
                - gaps_list (list): Liste des trous détectés
        """
        tarifs = bail.tarifications.order_by('date_debut')

        if not tarifs.exists():
            return False, ["Aucune tarification définie"]

        gaps = []

        for i in range(len(tarifs) - 1):
            tarif_current = tarifs[i]
            tarif_next = tarifs[i + 1]

            if tarif_current.date_fin:
                expected_next = tarif_current.date_fin + timedelta(days=1)
                if tarif_next.date_debut != expected_next:
                    gaps.append({
                        'end': tarif_current.date_fin,
                        'start': tarif_next.date_debut,
                        'days': (tarif_next.date_debut - tarif_current.date_fin).days - 1
                    })

        is_continuous = len(gaps) == 0

        if not is_continuous:
            logger.warning(f"Trous détectés dans tarifications de {bail}: {gaps}")

        return is_continuous, gaps

    @staticmethod
    def alertes_tarifications(bail, target_date=None):
        """
        Problèmes de tarification à signaler sur la fiche du bail.

        Un jour sans tarification empêche de produire quittance et
        régularisation pour la période concernée : mieux vaut le voir tout de
        suite que le découvrir en générant un document.

        Returns:
            list[str]: messages lisibles (liste vide si tout va bien)
        """
        from django.utils import timezone
        if target_date is None:
            target_date = timezone.localdate()

        tarifs = sorted(bail.tarifications.all(), key=lambda t: t.date_debut)
        if not tarifs:
            return ["Aucune tarification : aucun document ne peut être généré pour ce bail."]

        alertes = []
        if tarifs[0].date_debut > bail.date_debut:
            alertes.append(
                f"Aucune tarification du {bail.date_debut.strftime('%d/%m/%Y')} "
                f"au {(tarifs[0].date_debut - timedelta(days=1)).strftime('%d/%m/%Y')} "
                "(début du bail)."
            )
        for courant, suivant in zip(tarifs, tarifs[1:]):
            if courant.date_fin and suivant.date_debut > courant.date_fin + timedelta(days=1):
                alertes.append(
                    f"Aucune tarification du "
                    f"{(courant.date_fin + timedelta(days=1)).strftime('%d/%m/%Y')} au "
                    f"{(suivant.date_debut - timedelta(days=1)).strftime('%d/%m/%Y')}."
                )
        if bail.est_en_cours(target_date) and not bail.get_tarification_at(target_date):
            alertes.append("Aucune tarification en vigueur aujourd'hui.")
        return alertes

