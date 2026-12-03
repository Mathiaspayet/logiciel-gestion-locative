"""
Range une fois pour toutes les fichiers posés « à plat » dans le dossier
d'archives de chaque bien : <dossier>/<AAAA>/<Type>/<nom du fichier>.

Par défaut, n'affiche que le plan (ancien -> nouveau) sans rien toucher.
Avec --apply : déplace les fichiers (sans jamais écraser ni supprimer) et met
à jour les chemins enregistrés dans l'application. Voir core/rangement.py.

Sur le NAS (Planificateur de tâches, utilisateur root) :
    docker exec gestion_locative python manage.py ranger_archives
    docker exec gestion_locative python manage.py ranger_archives --apply
"""
from django.core.management.base import BaseCommand, CommandError

from core import archives, rangement
from core.models import Immeuble


class Command(BaseCommand):
    help = ("Range les archives à plat des biens dans <année>/<type>/. Sans option : aperçu seulement ; "
            "--apply pour déplacer.")

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help="Déplace vraiment les fichiers (sinon : simple aperçu, rien n'est touché).")
        parser.add_argument('--dry-run', action='store_true',
                            help="Aperçu seulement (comportement par défaut).")
        parser.add_argument('--immeuble', type=int, help="Seulement le bien portant ce numéro (id).")

    def handle(self, *args, **options):
        if options['apply'] and options['dry_run']:
            raise CommandError("Choisir --apply ou --dry-run, pas les deux.")
        if not archives.disponibles():
            raise CommandError("Le dossier des archives n'est pas monté dans le conteneur.")
        immeubles = None
        if options['immeuble'] is not None:
            immeubles = list(Immeuble.objects.filter(pk=options['immeuble']))
            if not immeubles:
                raise CommandError(f"Aucun bien n° {options['immeuble']}.")

        plan = rangement.planifier(immeubles)
        self.stdout.write(rangement.texte_du_plan(plan))
        if not options['apply']:
            self.stdout.write("\nAPERÇU SEULEMENT : rien n'a été déplacé. Pour ranger : ajouter --apply.")
            return
        if not plan['totaux']['fichiers']:
            self.stdout.write("\nRien à ranger.")
            return

        self.stdout.write("\nRangement en cours...")
        resultat = rangement.appliquer(plan, ecrire=self.stdout.write)
        self.stdout.write(f"\n✅ {resultat['deplaces']} fichier(s) rangé(s).")
        if resultat['erreurs']:
            self.stdout.write(f"❌ {len(resultat['erreurs'])} fichier(s) non rangé(s) (laissés à leur place) :")
            for erreur in resultat['erreurs']:
                self.stdout.write(f"   - {erreur}")
        if resultat['journal']:
            self.stdout.write(f"Journal : {resultat['journal']}")
