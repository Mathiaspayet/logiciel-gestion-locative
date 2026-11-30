"""
Boucle du planificateur (voir core/planificateur.py).

Lancée en arrière-plan au démarrage du conteneur (docker-entrypoint.sh).
Une erreur dans un passage est notée dans le journal sans arrêter la boucle.
"""
import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from core import planificateur

journal = logging.getLogger('core.planificateur')


class Command(BaseCommand):
    help = "Lance les tâches planifiées de l'application (sauvegarde de chaque nuit)."

    def handle(self, *args, **options):
        journal.info("Planificateur démarré")
        while True:
            close_old_connections()
            try:
                planificateur.tour()
            except Exception:  # noqa: BLE001 - la boucle ne doit jamais s'arrêter
                journal.exception("Erreur dans le planificateur")
            close_old_connections()
            time.sleep(60)
