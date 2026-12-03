"""
Après la restauration d'une sauvegarde allégée : remet dans l'application les
justificatifs qui n'y avaient pas été recopiés parce qu'une copie identique
était dans le dossier d'archives d'un bien (voir core/sauvegardes.py).

    python manage.py restaurer_justificatifs gestion_locative_2026-12-03_0300.tar.gz
    python manage.py restaurer_justificatifs - < justificatifs_dans_les_archives.json

La source est une sauvegarde (.tar.gz : chemin, ou simple nom d'une
sauvegarde du dossier des sauvegardes), le fichier
justificatifs_dans_les_archives.json, ou « - » pour le lire sur l'entrée
standard (c'est ce que fait le script de restauration du guide NAS).

Chaque fichier est relu dans les archives et vérifié (empreinte SHA-256) avant
d'être écrit. Rien n'est jamais remplacé : un justificatif déjà présent est
laissé tel quel. La commande peut donc être relancée sans risque.
"""
import sys

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Recopie depuis les archives les justificatifs listés dans une sauvegarde allégée."

    def add_arguments(self, parser):
        parser.add_argument('source', help="Sauvegarde .tar.gz, fichier JSON, ou « - » (entrée standard).")

    def handle(self, *args, **options):
        from core import sauvegardes

        source = options['source']
        try:
            manifeste = sauvegardes.lire_manifeste(sys.stdin.read() if source == '-' else source)
        except sauvegardes.ErreurSauvegarde as erreur:
            raise CommandError(str(erreur))
        if manifeste is None:
            self.stdout.write("Sauvegarde complète : tous les justificatifs y sont, rien à recopier.")
            return

        resultat = sauvegardes.remettre_justificatifs(manifeste)
        self.stdout.write(f"Justificatifs rangés dans les archives selon la sauvegarde : {len(manifeste['fichiers'])}")
        if resultat['recopies']:
            self.stdout.write(self.style.SUCCESS(
                f"✅ {len(resultat['recopies'])} recopié(s) depuis les archives."))
        if resultat['deja_la']:
            self.stdout.write(f"{len(resultat['deja_la'])} déjà en place (rien à faire).")
        problemes = (
            ('introuvables', "introuvable(s) dans les archives (supprimé(s) ou modifié(s) depuis la sauvegarde)"),
            ('differents', "déjà présent(s) avec un autre contenu : laissé(s) tel(s) quel(s)"),
            ('refuses', "ignoré(s) : chemin invalide"),
        )
        for cle, texte in problemes:
            if resultat[cle]:
                self.stdout.write(self.style.WARNING(f"⚠️ {len(resultat[cle])} {texte} :"))
                archive_de = {f.get('media'): f.get('archive') for f in manifeste['fichiers'] if isinstance(f, dict)}
                for chemin in resultat[cle]:
                    ligne = f"   - {chemin}"
                    if archive_de.get(chemin):
                        ligne += f" (copie attendue : {archive_de[chemin]})"
                    self.stdout.write(ligne)
