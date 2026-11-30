"""
Échange de fichiers avec le Chrome du NAS (projet veille_chrome_nas), que
Claude pilote avec son connecteur « Chrome du NAS ».

Deux dossiers du NAS, branchés par le docker-compose :

- TÉLÉCHARGEMENTS (settings.CHROME_TELECHARGEMENTS_DIR, lecture seule) : le
  dossier où Chrome enregistre ce qu'on y télécharge (factures EDF, relevés de
  la banque...). lister_telechargements() et importer() font entrer les
  fichiers choisis dans la boîte de réception (page Factures), comme une photo
  envoyée depuis le téléphone. L'application n'y écrit ni n'y supprime rien.
- À DÉPOSER (settings.CHROME_DEPOT_DIR) : l'application y prépare les fichiers
  que Claude dépose sur un site avec le pont (portail du comptable). Le pont
  les voit sous /app/a-deposer/... (CHEMIN_POUR_LE_PONT). L'application n'y
  remplace que ses propres sous-dossiers « AAAA-Tn ».
"""
import datetime
import os
import re
import shutil
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone

CHEMIN_POUR_LE_PONT = '/app/a-deposer'
MOTIF_DOSSIER_DEPOT = re.compile(r'^\d{4}-T[1-4]$')
NOMBRE_MAX = 100


class ErreurChrome(Exception):
    """Erreur expliquée en français."""


def dossier_telechargements():
    return Path(settings.CHROME_TELECHARGEMENTS_DIR)


def dossier_depot():
    return Path(settings.CHROME_DEPOT_DIR)


def _verifier(dossier, ecriture=False):
    if not dossier.is_dir() or (ecriture and not os.access(dossier, os.W_OK)):
        raise ErreurChrome(
            "Le dossier d'échange avec le Chrome du NAS n'est pas branché sur l'application "
            "(voir docs/MCP.md, section « Chrome du NAS »)."
        )


# --------------------------------------------------------------------------- téléchargements

def lister_telechargements(jours=14):
    """Fichiers récents du dossier des téléchargements que l'application sait lire."""
    from . import pieces
    from .models import PieceRecue

    dossier = dossier_telechargements()
    _verifier(dossier)
    limite = timezone.now() - datetime.timedelta(days=jours)
    fichiers = []
    for element in dossier.iterdir():
        if element.name.startswith('.') or not element.is_file():
            continue
        if element.suffix.lower() not in pieces.EXTENSIONS_ACCEPTEES:
            continue  # téléchargement en cours (.crdownload) ou format non pris en charge
        infos = element.stat()
        modifie = datetime.datetime.fromtimestamp(infos.st_mtime, tz=datetime.timezone.utc)
        if modifie < limite:
            continue
        fichiers.append({'nom': element.name, 'taille_ko': max(1, infos.st_size // 1024),
                         'telecharge_le': timezone.localtime(modifie), '_chemin': element})
    fichiers.sort(key=lambda f: f['telecharge_le'], reverse=True)
    fichiers = fichiers[:NOMBRE_MAX]

    # Déjà dans la boîte de réception ? (même contenu, quel que soit le nom)
    empreintes = {f['nom']: pieces.empreinte(f['_chemin'].read_bytes()) for f in fichiers
                  if f['_chemin'].stat().st_size <= pieces.TAILLE_MAX}
    connues = dict(PieceRecue.objects.filter(empreinte__in=empreintes.values()).values_list('empreinte', 'pk'))
    for f in fichiers:
        f['deja_importe_piece_id'] = connues.get(empreintes.get(f['nom']))
        del f['_chemin']
    return fichiers


def _fichier_telecharge(nom):
    """Chemin d'un fichier du dossier des téléchargements, sans possibilité d'en sortir."""
    dossier = dossier_telechargements()
    _verifier(dossier)
    if not nom or nom != os.path.basename(nom) or nom in ('.', '..'):
        raise ErreurChrome(f"Nom de fichier invalide : {nom!r} (un nom tel que donné par la liste).")
    chemin = (dossier / nom).resolve()
    if chemin.parent != dossier.resolve() or not chemin.is_file():
        raise ErreurChrome(f"« {nom} » n'est pas dans les téléchargements de Chrome.")
    return chemin


def importer(noms, note=''):
    """Fait entrer des fichiers téléchargés dans la boîte de réception (page Factures).

    Returns:
        liste de dict : nom, piece_id, deja (True si le même fichier était déjà reçu)
    """
    from . import pieces

    resultats = []
    for nom in noms:
        chemin = _fichier_telecharge(nom)
        try:
            piece, deja = pieces.enregistrer_piece(ContentFile(chemin.read_bytes(), name=nom), note)
        except pieces.ErreurPiece as e:
            raise ErreurChrome(str(e))
        resultats.append({'nom': nom, 'piece_id': (piece or deja).pk, 'deja': deja is not None})
    return resultats


# --------------------------------------------------------------------------- à déposer

def preparer_depot(annee, trimestre):
    """Copie les justificatifs du trimestre dans le dossier à déposer (remplace l'ancienne version).

    Returns:
        liste de dict : nom, taille_ko, chemin_pont (chemin à donner à l'outil de dépôt du pont)
    """
    from . import comptable

    racine = dossier_depot()
    _verifier(racine, ecriture=True)
    nom_dossier = comptable.cle(annee, trimestre)
    assert MOTIF_DOSSIER_DEPOT.match(nom_dossier)
    cible = racine / nom_dossier
    if cible.exists():
        shutil.rmtree(cible)  # notre propre dossier du trimestre, refait à neuf
    cible.mkdir(mode=0o755)
    _meme_proprietaire(racine, cible)

    resultats, deja = [], set()
    for nom_zip, contenu in comptable.fichiers(annee, trimestre):
        nom = os.path.basename(nom_zip)
        base, extension = os.path.splitext(nom)
        numero = 2
        while nom.lower() in deja:
            nom = f"{base}-{numero}{extension}"
            numero += 1
        deja.add(nom.lower())
        chemin = cible / nom
        chemin.write_bytes(contenu)
        os.chmod(chemin, 0o644)
        _meme_proprietaire(racine, chemin)
        resultats.append({'nom': nom, 'taille_ko': max(1, len(contenu) // 1024),
                          'chemin_pont': f"{CHEMIN_POUR_LE_PONT}/{nom_dossier}/{nom}"})
    return resultats


def _meme_proprietaire(dossier, chemin):
    """Le conteneur écrit en « root » : on redonne le fichier au propriétaire du dossier."""
    try:
        infos = dossier.stat()
        os.chown(chemin, infos.st_uid, infos.st_gid)
    except OSError:
        pass
