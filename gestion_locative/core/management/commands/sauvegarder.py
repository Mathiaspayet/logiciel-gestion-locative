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
        from core import sauvegardes

        destination = Path(options['destination'])
        try:
            resultat = sauvegardes.ecrire_archive(destination, base=self.chemin_base())
        except sauvegardes.ErreurSauvegarde as erreur:
            raise CommandError(str(erreur))
        self.stdout.write(self.style.SUCCESS(
            f"Sauvegarde creee : {destination} ({resultat['taille_ko']} Ko, "
            f"base + {resultat['nb_justificatifs']} justificatif(s))"
        ))
