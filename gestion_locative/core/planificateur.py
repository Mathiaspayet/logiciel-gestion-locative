"""
Planificateur de l'application : lance les tâches à heure fixe.

Il tourne dans un processus à part, démarré avec le conteneur
(docker-entrypoint.sh → « manage.py planificateur »), et se réveille chaque
minute. Il lance la sauvegarde de chaque nuit, les quittances automatiques et
le récapitulatif hebdomadaire des rappels (core/envois.py). Leurs réglages sont
dans la page Réglages.

Si le NAS était éteint à l'heure prévue, la sauvegarde est faite au
redémarrage (rattrapage) ; une seule tentative par échéance.
"""
import datetime
import logging

from django.utils import timezone

from . import envois, sauvegardes
from .models import Reglages

journal = logging.getLogger(__name__)


def derniere_echeance(heure, maintenant):
    """Dernier passage de l'heure prévue (aujourd'hui si elle est passée, sinon hier)."""
    prevue = maintenant.replace(hour=heure.hour, minute=heure.minute, second=0, microsecond=0)
    if maintenant < prevue:
        prevue -= datetime.timedelta(days=1)
    return prevue


def sauvegarde_due(reglages, maintenant=None):
    if not reglages.sauvegarde_active:
        return False
    maintenant = timezone.localtime(maintenant)
    echeance = derniere_echeance(reglages.sauvegarde_heure, maintenant)
    derniere = reglages.sauvegarde_derniere_tentative
    return derniere is None or derniere < echeance


def tour(maintenant=None):
    """Un passage du planificateur : lance ce qui est dû."""
    reglages = Reglages.charger()
    if sauvegarde_due(reglages, maintenant):
        sauvegardes.executer(reglages)
    # Une erreur dans les envois ne doit pas empêcher la sauvegarde (ni l'inverse).
    try:
        envois.tour(Reglages.charger(), maintenant)
    except Exception:  # noqa: BLE001
        journal.exception("Erreur pendant les envois d'e-mails")
