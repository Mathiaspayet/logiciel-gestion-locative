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
  même nom existe, le nouveau reçoit un suffixe (« -2 », « -3 »...) ; s'il a
  exactement le même contenu, il n'est pas recopié.
- RANGEMENT : chaque fichier va dans <dossier du bien>/<AAAA>/<Type>/ (année
  du document, type parmi TYPES_ARCHIVE), sous-dossiers créés au besoin.
- Seule exception au « jamais déplacer » : la commande ranger_archives
  (core/rangement.py), qui range une fois les fichiers posés à plat dans le
  dossier du bien, par deplacer_sans_ecraser() : sans rien supprimer.
- Aucun chemin ne peut sortir de la racine (« .. », lien symbolique, chemin
  absolu) : tout est vérifié après résolution du chemin réel.
- La sauvegarde allégée (core/sauvegardes.py) y cherche, en lecture seule, les
  copies identiques des justificatifs (copies_par_empreinte).
"""
import datetime
import hashlib
import os
import re
import stat
import unicodedata
from pathlib import Path

from django.conf import settings
from django.utils import timezone

# Fichiers techniques du NAS ou du système, masqués dans les listes.
NOMS_MASQUES = {'@eaDir', '#recycle', '#snapshot', '.SynologyWorkingDirectory', 'Thumbs.db', 'desktop.ini'}
NOMBRE_MAX_ELEMENTS = 300
TAILLE_MAX_FICHIER = 20 * 1024 * 1024  # 20 Mo

# Dossiers de rangement : code (utilisé par l'application et Claude) -> nom
# exact du dossier créé sous l'année.
TYPES_ARCHIVE = {
    'banque': 'Banque',
    'energie': 'Énergie',
    'eau': 'Eau',
    'impots': 'Impôts et taxes',
    'assurances': 'Assurances',
    'copropriete': 'Copropriété',
    'travaux': 'Travaux et entretien',
    'honoraires': 'Honoraires',
    'locataires': 'Locataires',
    'divers': 'Divers',
}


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


def _cle_de_nom(nom):
    """Nom comparable : « Énergie » écrit depuis un Mac (accents décomposés) ou
    « énergie » désignent le même dossier."""
    return unicodedata.normalize('NFC', nom).casefold()


def _verifier_sous_dossier(parent, element):
    """L'élément doit être un vrai dossier, directement dans parent (pas un lien)."""
    if element.is_symlink() or element.resolve() != parent / element.name:
        raise ErreurArchives(f"« {element.name} » est un lien et non un dossier : rangement refusé.")
    if not element.is_dir():
        raise ErreurArchives(f"« {element.name} » existe déjà et n'est pas un dossier : rangement impossible.")
    return element


def _trouver_sous_dossier(parent, nom):
    """Sous-dossier existant de parent portant ce nom (casse et accents tolérés), ou None."""
    cle = _cle_de_nom(nom)
    for element in parent.iterdir():
        if _visible(element.name) and _cle_de_nom(element.name) == cle:
            return _verifier_sous_dossier(parent, element)
    return None


def _sous_dossier(parent, nom):
    """Sous-dossier « nom » de parent, créé s'il n'existe pas encore (ajout seulement)."""
    existant = _trouver_sous_dossier(parent, nom)
    if existant is not None:
        return existant
    nouveau = parent / nom
    try:
        os.mkdir(nouveau, 0o775)
        _meme_proprietaire_que(parent, nouveau)
    except FileExistsError:
        pass
    return _verifier_sous_dossier(parent, nouveau)


def _verifier_rangement(annee, type_archive):
    if type_archive not in TYPES_ARCHIVE:
        raise ErreurArchives(f"type_archive : valeurs possibles {', '.join(TYPES_ARCHIVE)}.")
    if not isinstance(annee, int) or not 1900 <= annee <= 2100:
        raise ErreurArchives(f"Année de rangement invalide : {annee!r}.")


def dossier_du_bien(immeuble):
    """Dossier d'archives de l'immeuble (chemin absolu vérifié), où l'écriture est permise."""
    if not immeuble.dossier_archives:
        raise ErreurArchives(
            f"Aucun dossier d'archives n'est choisi pour « {immeuble.nom} » : l'écriture y est interdite. "
            "Choisissez-le d'abord avec la personne (outil definir_dossier_archives ou fiche de l'immeuble)."
        )
    return chemin_reel(verifier_dossier_ecriture(immeuble.dossier_archives))


def dossier_de_rangement(dossier, annee, type_archive):
    """<dossier>/<AAAA>/<Type>, sous-dossiers créés au besoin."""
    _verifier_rangement(annee, type_archive)
    return _sous_dossier(_sous_dossier(dossier, str(annee)), TYPES_ARCHIVE[type_archive])


def chemin_de_rangement(immeuble, annee=None, type_archive=None):
    """Chemin relatif (lecture) du dossier du bien, de son année, puis de son type.

    Ne crée rien : si le sous-dossier n'existe pas encore, une erreur l'explique.
    """
    if not immeuble.dossier_archives:
        raise ErreurArchives(f"Aucun dossier d'archives n'est choisi pour « {immeuble.nom} ».")
    dossier = chemin_reel(immeuble.dossier_archives)
    if not dossier.is_dir():
        raise ErreurArchives(f"Le dossier d'archives de « {immeuble.nom} » est introuvable.")
    if type_archive is not None and annee is None:
        raise ErreurArchives("type_archive demande aussi annee.")
    for nom in ([str(annee)] if annee is not None else []) + (
            [TYPES_ARCHIVE.get(type_archive, '')] if type_archive is not None else []):
        if not nom:
            raise ErreurArchives(f"type_archive : valeurs possibles {', '.join(TYPES_ARCHIVE)}.")
        suivant = _trouver_sous_dossier(dossier, nom)
        if suivant is None:
            raise ErreurArchives(f"Pas encore de dossier « {nom} » dans « {relatif_depuis(dossier)} ».")
        dossier = suivant
    return relatif_depuis(dossier)


def _meme_contenu(chemin, contenu):
    """Le fichier existant (vrai fichier, pas un lien) a-t-il exactement ce contenu ?"""
    try:
        infos = os.lstat(chemin)
        if not stat.S_ISREG(infos.st_mode) or infos.st_size != len(contenu):
            return False
        with open(chemin, 'rb') as fichier:
            return fichier.read() == contenu
    except OSError:
        return False


def enregistrer_nouveau_fichier(immeuble, nom_fichier, contenu, *, annee, type_archive):
    """Écrit un NOUVEAU fichier dans <dossier d'archives>/<annee>/<Type>/.

    Ne remplace jamais un fichier existant : un suffixe est ajouté au nom. Si
    un fichier de ce nom (ou de ses variantes « -2 »...) a déjà exactement ce
    contenu, rien n'est écrit et son chemin est renvoyé.
    Renvoie le chemin relatif du fichier.
    """
    _verifier_rangement(annee, type_archive)
    if len(contenu) > TAILLE_MAX_FICHIER:
        raise ErreurArchives("Fichier trop volumineux (20 Mo maximum).")
    dossier = dossier_de_rangement(dossier_du_bien(immeuble), annee, type_archive)
    nom = nom_de_fichier_sur(nom_fichier)
    base, extension = os.path.splitext(nom)

    for numero in range(1, 1000):
        candidat = dossier / (nom if numero == 1 else f"{base}-{numero}{extension}")
        try:
            # O_EXCL : échoue si le fichier existe déjà (même un lien symbolique).
            descripteur = os.open(candidat, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o664)
        except FileExistsError:
            if _meme_contenu(candidat, contenu):
                return relatif_depuis(candidat)
            continue
        with os.fdopen(descripteur, 'wb') as fichier:
            fichier.write(contenu)
        _meme_proprietaire_que(dossier, candidat)
        return relatif_depuis(candidat)
    raise ErreurArchives("Impossible de trouver un nom de fichier libre.")


# --------------------------------------------------------------------------- rangement des anciens fichiers

def fichiers_a_plat(dossier):
    """Fichiers posés directement dans le dossier d'un bien (pas les sous-dossiers,
    ni les liens, ni les fichiers cachés ou techniques du NAS)."""
    fichiers, dossiers = [], []
    for element in sorted(dossier.iterdir(), key=lambda e: e.name.lower()):
        if not _visible(element.name) or element.is_symlink():
            continue
        if element.is_dir():
            dossiers.append(element.name)
        elif element.is_file():
            fichiers.append(element)
    return fichiers, dossiers


def deplacer_sans_ecraser(source, destination):
    """Déplace un fichier vers un nom LIBRE du même disque, sans jamais écraser.

    Un « lien dur » crée d'abord le nouveau nom (refusé si ce nom existe), puis
    l'ancien nom est retiré : le contenu n'est jamais copié ni effacé.
    """
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    try:
        os.link(source, destination)
    except FileExistsError:
        raise
    except OSError:
        # Disque sans liens durs : renommage simple, après la vérification ci-dessus.
        os.rename(source, destination)
        return
    os.unlink(source)


# --------------------------------------------------------------------------- copies identiques (lecture seule)

def empreinte_du_fichier(chemin):
    """Empreinte SHA-256 du contenu : deux fichiers de même empreinte sont identiques."""
    calcul = hashlib.sha256()
    with open(chemin, 'rb') as fichier:
        for bloc in iter(lambda: fichier.read(1024 * 1024), b''):
            calcul.update(bloc)
    return calcul.hexdigest()


def dossiers_des_biens():
    """Dossiers d'archives (chemins absolus vérifiés) des biens qui en ont un.

    Lecture seule. Un dossier introuvable ou refusé est simplement ignoré.
    """
    from .models import Immeuble

    if not disponibles():
        return []
    dossiers = []
    for relatif in Immeuble.objects.exclude(dossier_archives='').values_list('dossier_archives', flat=True):
        try:
            dossier = chemin_reel(relatif)
        except ErreurArchives:
            continue
        if dossier != racine().resolve() and dossier.is_dir() and dossier not in dossiers:
            dossiers.append(dossier)
    return dossiers


def fichiers_du_dossier(dossier):
    """Tous les vrais fichiers sous un dossier, sous-dossiers compris : (chemin, taille).

    Les liens symboliques ne sont pas suivis ; les fichiers cachés et les
    dossiers techniques du NAS (@eaDir, #recycle...) sont ignorés.
    """
    for parent, sous_dossiers, fichiers in os.walk(dossier):
        sous_dossiers[:] = [nom for nom in sous_dossiers if _visible(nom)]
        for nom in fichiers:
            if not _visible(nom):
                continue
            chemin = Path(parent) / nom
            try:
                infos = os.lstat(chemin)
            except OSError:
                continue
            if stat.S_ISREG(infos.st_mode):
                yield chemin, infos.st_size


def copies_par_empreinte(dossiers, tailles):
    """{empreinte: chemin} des fichiers de ces dossiers dont la taille est dans `tailles`.

    Seuls les fichiers d'une taille recherchée sont lus : c'est rapide même si
    les archives sont grandes.
    """
    tailles = set(tailles)
    copies = {}
    if not tailles:
        return copies
    for dossier in dossiers:
        for chemin, taille in fichiers_du_dossier(dossier):
            if taille in tailles:
                try:
                    copies.setdefault(empreinte_du_fichier(chemin), chemin)
                except OSError:
                    continue
    return copies


def copie_dans_le_bien(immeuble, contenu):
    """Chemin relatif d'un fichier du dossier d'archives du bien qui a exactement
    ce contenu, ou None (aucun, ou pas de dossier d'archives)."""
    try:
        dossier = dossier_du_bien(immeuble)
    except ErreurArchives:
        return None
    trouve = copies_par_empreinte([dossier], {len(contenu)}).get(hashlib.sha256(contenu).hexdigest())
    return relatif_depuis(trouve) if trouve else None


def _meme_proprietaire_que(dossier, fichier):
    """Le conteneur écrit en « root » : on redonne le fichier (ou le sous-dossier)
    au propriétaire du dossier, pour que l'utilisateur puisse le gérer
    normalement depuis le NAS."""
    try:
        infos = dossier.stat()
        os.chown(fichier, infos.st_uid, infos.st_gid)
    except OSError:
        pass
