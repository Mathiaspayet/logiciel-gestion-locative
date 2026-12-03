"""
Copie dans les archives des biens les justificatifs déjà enregistrés dans
l'application (dépenses, charges non récupérables, relevés du syndic) qui n'y
sont pas encore. Voir core/justificatifs.py.

    python manage.py archiver_justificatifs            # aperçu : ne copie rien
    python manage.py archiver_justificatifs --apply    # copie

Rien n'est déplacé ni supprimé : les justificatifs restent dans l'application,
une copie est ajoutée dans <dossier d'archives du bien>/<AAAA>/<Type>/. Un
fichier déjà présent à l'identique dans le dossier du bien n'est pas recopié.
"""
from django.core.management.base import BaseCommand

ETATS = (
    ('a_copier', "À copier dans les archives"),
    ('deja', "Déjà dans les archives (rien à faire)"),
    ('sans_dossier', "Bien sans dossier d'archives (laissé dans la sauvegarde)"),
    ('absent', "Fichier introuvable dans l'application"),
    ('erreur', "Impossible pour l'instant"),
)


class Command(BaseCommand):
    help = "Copie dans les archives des biens les justificatifs qui n'y sont pas encore (aperçu sans --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help="Faire les copies (sinon : aperçu seulement).")

    def handle(self, *args, **options):
        from core import justificatifs

        lignes = justificatifs.plan()
        if not lignes:
            self.stdout.write("Aucun justificatif enregistré dans l'application.")
            return
        for etat, titre in ETATS:
            choisies = [ligne for ligne in lignes if ligne['etat'] == etat]
            if not choisies:
                continue
            self.stdout.write(f"\n{titre} : {len(choisies)}")
            for ligne in choisies:
                detail = f" -> {ligne['detail']}" if etat == 'a_copier' else f" ({ligne['detail']})"
                self.stdout.write(f"   - {ligne['justificatif']}{detail}")

        a_copier = sum(1 for ligne in lignes if ligne['etat'] == 'a_copier')
        if not a_copier:
            self.stdout.write("\nRien à copier.")
            return
        if not options['apply']:
            self.stdout.write(self.style.WARNING(
                f"\nAPERÇU SEULEMENT : rien n'a été copié. Relancer avec --apply pour copier "
                f"{a_copier} justificatif(s)."))
            return
        copies, erreurs = justificatifs.appliquer(lignes)
        for justificatif, erreur in erreurs:
            self.stdout.write(self.style.ERROR(f"❌ {justificatif} : {erreur}"))
        self.stdout.write(self.style.SUCCESS(f"\n✅ {len(copies)} justificatif(s) copié(s) dans les archives."))
