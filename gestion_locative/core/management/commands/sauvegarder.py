"""
Sauvegarde complete : base de donnees + justificatifs uploades, en une archive.

    python manage.py sauvegarder /tmp/sauvegarde.tar.gz

Pourquoi une commande plutot qu'un simple « copier le fichier db.sqlite3 » ?
- Copier le fichier pendant que l'application ecrit dedans peut produire une
  copie abimee. La copie passe ici par l'API de sauvegarde de SQLite, prevue
  pour fonctionner pendant que la base est utilisee.
- Les justificatifs fiscaux (dossier media) ne sont pas dans la base : ils
  doivent etre sauvegardes avec elle, sinon ils sont perdus.

Contenu de l'archive :
    db.sqlite3   copie coherente de la base (verifiee par PRAGMA integrity_check)
    media/       les fichiers uploades (absent s'il n'y en a aucun)
"""
import sqlite3
import tarfile
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Cree une archive .tar.gz contenant la base SQLite et les justificatifs (media)."

    def add_arguments(self, parser):
        parser.add_argument(
            'destination',
            help="Chemin de l'archive a creer, par exemple /tmp/sauvegarde.tar.gz",
        )

    def chemin_base(self):
        """Fichier SQLite a sauvegarder (methode separee pour pouvoir la tester)."""
        return Path(settings.DATABASES['default']['NAME'])

    def handle(self, *args, **options):
        destination = Path(options['destination'])
        base = self.chemin_base()
        media = Path(settings.MEDIA_ROOT)

        if not base.is_file():
            raise CommandError(f"Base de donnees introuvable : {base}")
        if not destination.parent.is_dir():
            raise CommandError(f"Le dossier de destination n'existe pas : {destination.parent}")

        with tempfile.TemporaryDirectory() as dossier_tmp:
            copie = Path(dossier_tmp) / 'db.sqlite3'

            # Copie coherente, meme si l'application ecrit pendant la sauvegarde.
            source = sqlite3.connect(base)
            cible = sqlite3.connect(copie)
            try:
                source.backup(cible)
                verification = cible.execute('PRAGMA integrity_check').fetchone()[0]
            finally:
                cible.close()
                source.close()
            if verification != 'ok':
                raise CommandError(f"La copie de la base est corrompue : {verification}")

            with tarfile.open(destination, 'w:gz') as archive:
                archive.add(copie, arcname='db.sqlite3')
                nb_fichiers = 0
                if media.is_dir():
                    archive.add(media, arcname='media')
                    nb_fichiers = sum(1 for f in media.rglob('*') if f.is_file())

        taille_ko = destination.stat().st_size // 1024
        self.stdout.write(self.style.SUCCESS(
            f"Sauvegarde creee : {destination} ({taille_ko} Ko, base + {nb_fichiers} justificatif(s))"
        ))
