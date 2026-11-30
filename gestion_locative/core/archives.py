"""
Accès aux archives du NAS : le dossier qui contient les documents des biens.

Ce dossier est « monté » dans le conteneur (docker-compose) à l'adresse
settings.ARCHIVES_DIR (par défaut /archives). Il contient les documents de
l'utilisateur : ce module est la SEULE porte d'accès, et il applique des
règles strictes pour ne jamais abîmer ce qui existe.

Règles :
- LECTURE : partout sous la racine (pour parcourir et retrouver les dossiers).
- ÉCRITURE : uniquement dans le dossier d'archives choisi pour un immeuble
  (Immeuble.dossier_archives), et uniquement des fichiers NOUVEAUX :
  jamais d'écrasement, de déplacement ni de suppression. Si un fichier du
  même nom existe, le nouveau reçoit un suffixe (« -2 », « -3 »...).
- Aucun chemin ne peut sortir de la racine (« .. », lien symbolique, chemin
  absolu) : tout est vérifié après résolution du chemin réel.
"""
import datetime
import os
import re
from pathlib import Path

from django.conf import settings
from django.utils import timezone

# Fichiers techniques du NAS ou du système, masqués dans les listes.
NOMS_MASQUES = {'@eaDir', '#recycle', '#snapshot', '.SynologyWorkingDirectory', 'Thumbs.db', 'desktop.ini'}
NOMBRE_MAX_ELEMENTS = 300
TAILLE_MAX_FICHIER = 20 * 1024 * 1024  # 20 Mo


class ErreurArchives(Exception):
    """Erreur expliquée à l'utilisateur ou à Claude (en français)."""


def racine():
    return Path(settings.ARCHIVES_DIR)


def disponibles():
    """Le dossier des archives est-il monté dans le conteneur ?"""
    return racine().is_dir()


def _verifier_disponibles():
    if not disponibles():
        raise ErreurArchives(
            "Le dossier des archives du NAS n'est pas accessible à l'application : "
            "il doit être ajouté dans le docker-compose (voir docs/MCP.md, « Archives »)."
        )


def normaliser(relatif):
    """« /Appart A//Factures/ » -> « Appart A/Factures » (chemin relatif à la racine)."""
    relatif = (relatif or '').replace('\\', '/').strip()
    if '\x00' in relatif:
        raise ErreurArchives("Chemin invalide.")
    parties = [p for p in relatif.split('/') if p not in ('', '.')]
    if '..' in parties:
        raise ErreurArchives("Chemin invalide : « .. » n'est pas autorisé.")
    return '/'.join(parties)


def chemin_reel(relatif):
    """Chemin absolu vérifié : il doit rester sous la racine, liens symboliques compris."""
    _verifier_disponibles()
    base = racine().resolve()
    cible = (base / normaliser(relatif)).resolve()
    if cible != base and base not in cible.parents:
        raise ErreurArchives("Ce chemin sort du dossier des archives : accès refusé.")
    return cible


def relatif_depuis(chemin):
    rel = chemin.relative_to(racine().resolve()).as_posix()
    return '' if rel == '.' else rel


def _visible(nom):
    return not nom.startswith('.') and nom not in NOMS_MASQUES


def lister(relatif=''):
    """Contenu d'un dossier : sous-dossiers et fichiers (lecture seule)."""
    dossier = chemin_reel(relatif)
    if not dossier.is_dir():
        raise ErreurArchives(f"« {normaliser(relatif) or '/'} » n'est pas un dossier existant.")

    dossiers, fichiers = [], []
    elements = sorted(
        (e for e in dossier.iterdir() if _visible(e.name)),
        key=lambda e: (not e.is_dir(), e.name.lower()),
    )
    prefixe = relatif_depuis(dossier)
    for element in elements[:NOMBRE_MAX_ELEMENTS]:
        # Un lien symbolique qui sortirait des archives sera refusé à l'ouverture (chemin_reel).
        rel = f"{prefixe}/{element.name}" if prefixe else element.name
        if element.is_dir():
            dossiers.append({'nom': element.name, 'chemin': rel})
        elif element.is_file():
            infos = element.stat()
            fichiers.append({
                'nom': element.name,
                'chemin': rel,
                'taille_ko': max(1, infos.st_size // 1024),
                'modifie_le': timezone.localtime(
                    datetime.datetime.fromtimestamp(infos.st_mtime, tz=datetime.timezone.utc)
                ).strftime('%Y-%m-%d'),
            })
    return {
        'chemin': relatif_depuis(dossier),
        'dossiers': dossiers,
        'fichiers': fichiers,
        'liste_tronquee': len(elements) > NOMBRE_MAX_ELEMENTS,
    }


def fichier_lisible(relatif):
    """Chemin d'un fichier existant des archives (pour le télécharger)."""
    chemin = chemin_reel(relatif)
    if not chemin.is_file():
        raise ErreurArchives("Fichier introuvable dans les archives.")
    return chemin


def verifier_dossier_ecriture(relatif):
    """Contrôle d'un dossier proposé comme dossier d'archives d'un bien.

    Il doit exister, être sous la racine, et ne pas être la racine elle-même
    (on n'autorise jamais l'écriture « partout »).
    """
    relatif = normaliser(relatif)
    if not relatif:
        raise ErreurArchives(
            "Choisissez un sous-dossier propre au bien : l'écriture à la racine des archives n'est pas permise."
        )
    trouve = retrouver_dossier(relatif)
    if trouve is None:
        racine_visible = ", ".join(d['nom'] for d in lister('')['dossiers'][:15]) or "aucun"
        raise ErreurArchives(
            f"Le dossier « {relatif} » n'existe pas dans les archives. Indiquez le chemin à partir du "
            f"dossier partagé (dossiers disponibles à sa racine : {racine_visible})."
        )
    if not trouve:
        raise ErreurArchives(
            "Choisissez un sous-dossier propre au bien : l'écriture à la racine des archives n'est pas permise."
        )
    return trouve


def retrouver_dossier(relatif):
    """Retrouve un dossier des archives, même à partir d'un chemin complet.

    On accepte le chemin vu depuis le NAS ou Windows, par exemple
    « /volume1/Partage/Archives/Bien A/Factures » ou « Z:\\Bien A\\Factures » :
    on retire un à un les premiers éléments jusqu'à tomber sur un dossier
    existant des archives (« Bien A/Factures »). Le chemin le plus long est
    essayé en premier, pour garder le dossier le plus précis.

    Renvoie le chemin relatif ('' pour la racine), ou None si rien ne correspond.
    """
    parties = normaliser(relatif).split('/') if normaliser(relatif) else []
    for debut in range(len(parties)):
        # chemin_reel refuse net un chemin qui sortirait des archives (lien
        # symbolique) : on n'essaie pas alors un dossier plus court, qui ne
        # serait peut-être pas celui voulu.
        dossier = chemin_reel('/'.join(parties[debut:]))
        if dossier.is_dir():
            return relatif_depuis(dossier)
    return None


_CARACTERES_INTERDITS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def nom_de_fichier_sur(nom):
    """Nom de fichier sans séparateur de dossier ni caractère refusé par le NAS."""
    nom = _CARACTERES_INTERDITS.sub('_', (nom or '').strip()).strip(' .')
    if not nom or not _visible(nom):
        raise ErreurArchives("Nom de fichier invalide.")
    racine_nom, extension = os.path.splitext(nom)
    return racine_nom[:150] + extension[:10]


def enregistrer_nouveau_fichier(immeuble, nom_fichier, contenu):
    """Écrit un NOUVEAU fichier dans le dossier d'archives de l'immeuble.

    Ne remplace jamais un fichier existant : un suffixe est ajouté au nom.
    Renvoie le chemin relatif du fichier créé.
    """
    if not immeuble.dossier_archives:
        raise ErreurArchives(
            f"Aucun dossier d'archives n'est choisi pour « {immeuble.nom} » : l'écriture y est interdite. "
            "Choisissez-le d'abord avec la personne (outil definir_dossier_archives ou fiche de l'immeuble)."
        )
    if len(contenu) > TAILLE_MAX_FICHIER:
        raise ErreurArchives("Fichier trop volumineux (20 Mo maximum).")

    dossier = chemin_reel(verifier_dossier_ecriture(immeuble.dossier_archives))
    nom = nom_de_fichier_sur(nom_fichier)
    base, extension = os.path.splitext(nom)

    for numero in range(1, 1000):
        candidat = dossier / (nom if numero == 1 else f"{base}-{numero}{extension}")
        try:
            # O_EXCL : échoue si le fichier existe déjà (même un lien symbolique).
            descripteur = os.open(candidat, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o664)
        except FileExistsError:
            continue
        with os.fdopen(descripteur, 'wb') as fichier:
            fichier.write(contenu)
        _meme_proprietaire_que(dossier, candidat)
        return relatif_depuis(candidat)
    raise ErreurArchives("Impossible de trouver un nom de fichier libre.")


def _meme_proprietaire_que(dossier, fichier):
    """Le conteneur écrit en « root » : on redonne le fichier au propriétaire
    du dossier, pour que l'utilisateur puisse le gérer normalement depuis le NAS."""
    try:
        infos = dossier.stat()
        os.chown(fichier, infos.st_uid, infos.st_gid)
    except OSError:
        pass
