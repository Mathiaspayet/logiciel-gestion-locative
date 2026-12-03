"""
Sauvegardes de l'application : base de données + justificatifs, en une archive.

Elles sont faites chaque nuit par le planificateur (core/planificateur.py), ou
à la demande (page Réglages, commande « manage.py sauvegarder »).

Le dossier des sauvegardes (settings.SAUVEGARDES_DIR, /sauvegardes dans le
conteneur, branché par le docker-compose) est RÉSERVÉ à l'application. Elle y
supprime ses propres anciennes sauvegardes pour n'en garder qu'un certain
nombre : uniquement les fichiers « gestion_locative_AAAA-MM-JJ_HHMM.tar.gz ».
Aucun autre fichier de ce dossier n'est jamais touché.

Contenu d'une archive :
    db.sqlite3   copie cohérente de la base (vérifiée par PRAGMA integrity_check)
    media/       les fichiers envoyés dans l'application (justificatifs fiscaux)
    justificatifs_dans_les_archives.json   (sauvegarde allégée seulement)

Sauvegarde allégée (réglage « sauvegarde_allegee », activé par défaut) : un
justificatif dont une copie IDENTIQUE (même empreinte SHA-256) se trouve dans
le dossier d'archives d'un bien n'est pas recopié chaque nuit, puisque ce
dossier est déjà sauvegardé par le NAS. Il est noté dans
justificatifs_dans_les_archives.json (chemin dans media, chemin dans les
archives, empreinte, taille) ; après une restauration, la commande
« restaurer_justificatifs » le recopie depuis les archives (voir
GUIDE_INSTALLATION_NAS.md, « Restaurer une sauvegarde »). Si les archives ne
sont pas accessibles, rien n'est exclu : la sauvegarde est alors complète.
"""
import datetime
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
from pathlib import Path

from django.conf import settings
from django.utils import timezone

journal = logging.getLogger(__name__)

PREFIXE = 'gestion_locative_'
MOTIF = re.compile(r'^gestion_locative_(\d{4}-\d{2}-\d{2}_\d{4})(?:-(\d+))?\.tar\.gz$')
EXTENSION_PARTIELLE = '.partiel'
MANIFESTE = 'justificatifs_dans_les_archives.json'
RETARD_ALERTE = datetime.timedelta(days=2)


class ErreurSauvegarde(Exception):
    """Erreur expliquée en français."""


def dossier():
    return Path(settings.SAUVEGARDES_DIR)


def disponible():
    """Le dossier des sauvegardes est-il branché et accessible en écriture ?"""
    return dossier().is_dir() and os.access(dossier(), os.W_OK)


def chemin_base():
    """Fichier SQLite à sauvegarder (fonction séparée pour pouvoir la tester)."""
    return Path(settings.DATABASES['default']['NAME'])


def justificatifs_dans_les_archives(media):
    """Fichiers de media dont une copie identique est dans le dossier d'archives d'un bien.

    Lecture seule. Si les archives ne sont pas accessibles, la liste est vide
    (rien n'est alors exclu de la sauvegarde).

    Returns:
        (fichiers, dossiers) : fichiers = liste de dicts {media, archive,
        sha256, taille} (media relatif au dossier media, archive relatif à la
        racine des archives) ; dossiers = dossiers d'archives des biens
        (relatifs), où chercher une copie déplacée lors d'une restauration.
    """
    from . import archives

    media = Path(media)
    if not media.is_dir():
        return [], []
    try:
        dossiers = archives.dossiers_des_biens()
        fichiers = [(chemin, chemin.stat().st_size) for chemin in sorted(media.rglob('*'))
                    if chemin.is_file() and not chemin.is_symlink()]
        copies = archives.copies_par_empreinte(dossiers, {taille for _, taille in fichiers})
        tailles_trouvees = {copie.stat().st_size for copie in copies.values()}
        trouves = []
        for chemin, taille in fichiers:
            if taille not in tailles_trouvees:
                continue
            empreinte = archives.empreinte_du_fichier(chemin)
            if empreinte in copies:
                trouves.append({
                    'media': chemin.relative_to(media).as_posix(),
                    'archive': archives.relatif_depuis(copies[empreinte]),
                    'sha256': empreinte,
                    'taille': taille,
                })
        return trouves, [archives.relatif_depuis(dossier) for dossier in dossiers]
    except (OSError, archives.ErreurArchives) as erreur:
        journal.warning("Archives illisibles : sauvegarde complète des justificatifs (%s)", erreur)
        return [], []


def _ajouter_texte(archive, nom, texte):
    contenu = texte.encode('utf-8')
    infos = tarfile.TarInfo(nom)
    infos.size = len(contenu)
    infos.mtime = int(timezone.now().timestamp())
    infos.mode = 0o644
    archive.addfile(infos, io.BytesIO(contenu))


def ecrire_archive(destination, base=None, alleger=False):
    """Écrit l'archive (base + justificatifs) à l'emplacement donné.

    La copie de la base passe par l'API de sauvegarde de SQLite : elle reste
    correcte même si l'application écrit au même moment.

    alleger=True : les justificatifs déjà présents, identiques, dans les
    archives d'un bien ne sont pas recopiés ; ils sont listés dans MANIFESTE.

    Returns:
        dict: nb_justificatifs (dans l'archive), nb_dans_les_archives (non
        recopiés), taille_ko
    """
    destination = Path(destination)
    base = Path(base) if base else chemin_base()
    media = Path(settings.MEDIA_ROOT)

    if not base.is_file():
        raise ErreurSauvegarde(f"Base de données introuvable : {base}")
    if not destination.parent.is_dir():
        raise ErreurSauvegarde(f"Le dossier de destination n'existe pas : {destination.parent}")

    with tempfile.TemporaryDirectory() as dossier_tmp:
        copie = Path(dossier_tmp) / 'db.sqlite3'
        source = sqlite3.connect(base)
        cible = sqlite3.connect(copie)
        try:
            source.backup(cible)
            verification = cible.execute('PRAGMA integrity_check').fetchone()[0]
        finally:
            cible.close()
            source.close()
        if verification != 'ok':
            raise ErreurSauvegarde(f"La copie de la base est corrompue : {verification}")

        dans_les_archives, dossiers = justificatifs_dans_les_archives(media) if alleger else ([], [])
        exclus = {f"media/{fichier['media']}" for fichier in dans_les_archives}
        nb_justificatifs = 0

        def filtre(infos):
            nonlocal nb_justificatifs
            if infos.name in exclus:
                return None
            if infos.isfile():
                nb_justificatifs += 1
            return infos

        with tarfile.open(destination, 'w:gz') as archive:
            archive.add(copie, arcname='db.sqlite3')
            if media.is_dir():
                archive.add(media, arcname='media', filter=filtre)
            if dans_les_archives:
                _ajouter_texte(archive, MANIFESTE, json.dumps({
                    'version': 1,
                    'cree_le': timezone.localtime().isoformat(timespec='seconds'),
                    'explication': (
                        "Justificatifs non recopiés dans cette sauvegarde : une copie identique est dans "
                        "le dossier d'archives d'un bien. Après une restauration, la commande "
                        "« python manage.py restaurer_justificatifs » les recopie depuis les archives."
                    ),
                    'dossiers_archives': dossiers,
                    'fichiers': dans_les_archives,
                }, ensure_ascii=False, indent=1))

    return {'nb_justificatifs': nb_justificatifs, 'nb_dans_les_archives': len(dans_les_archives),
            'taille_ko': max(1, destination.stat().st_size // 1024)}


def lire_manifeste(source):
    """Liste des justificatifs rangés dans les archives, lue depuis :
    une sauvegarde .tar.gz (chemin, ou nom d'une sauvegarde du dossier des
    sauvegardes), un fichier JSON, ou le texte JSON lui-même.

    Renvoie None si la sauvegarde n'en contient pas (sauvegarde complète).
    """
    if isinstance(source, str) and source.lstrip().startswith('{'):
        texte = source
    else:
        chemin = Path(source)
        if not chemin.exists() and MOTIF.match(chemin.name):
            chemin = dossier() / chemin.name
        if not chemin.is_file():
            raise ErreurSauvegarde(f"Fichier introuvable : {source}")
        if chemin.name.endswith('.tar.gz'):
            try:
                with tarfile.open(chemin, 'r:gz') as archive:
                    try:
                        membre = archive.extractfile(MANIFESTE)
                    except KeyError:
                        return None
                    texte = membre.read() if membre else None
            except (tarfile.TarError, OSError) as erreur:
                raise ErreurSauvegarde(f"Sauvegarde illisible : {erreur}")
            if texte is None:
                return None
        else:
            texte = chemin.read_bytes()
    try:
        manifeste = json.loads(texte)
    except ValueError:
        raise ErreurSauvegarde("La liste des justificatifs n'est pas un JSON valide.")
    if not isinstance(manifeste, dict) or not isinstance(manifeste.get('fichiers'), list):
        raise ErreurSauvegarde("La liste des justificatifs n'a pas le format attendu.")
    return manifeste


def _chemin_dans_media(media, relatif):
    """Chemin absolu d'un fichier de media, ou None si le chemin sortirait de media."""
    relatif = str(relatif or '')
    parties = [p for p in relatif.replace('\\', '/').split('/') if p not in ('', '.')]
    if not parties or relatif.startswith('/') or '..' in parties or '\x00' in relatif:
        return None
    cible = media.joinpath(*parties)
    parent = cible.parent.resolve()
    if parent != media and media not in parent.parents:
        return None
    return cible


def _copie_valide(chemin, empreinte, taille):
    """Contenu du fichier s'il a exactement la taille et l'empreinte attendues, sinon None."""
    try:
        if chemin.is_symlink() or not chemin.is_file() or chemin.stat().st_size != taille:
            return None
        contenu = chemin.read_bytes()
    except OSError:
        return None
    return contenu if hashlib.sha256(contenu).hexdigest() == empreinte else None


def remettre_justificatifs(manifeste):
    """Recopie depuis les archives les justificatifs du manifeste absents de media.

    Pour chaque fichier : d'abord à l'emplacement noté dans la sauvegarde, puis,
    s'il a été déplacé ou renommé, par son empreinte dans les dossiers
    d'archives des biens, et en dernier recours dans toutes les archives.
    Le contenu est vérifié (empreinte SHA-256) avant d'être écrit. Un fichier
    déjà présent dans media n'est jamais remplacé.

    Returns:
        dict de listes (chemins dans media) : recopies, deja_la, differents,
        introuvables, refuses (chemin invalide).
    """
    from . import archives

    media = Path(settings.MEDIA_ROOT).resolve()
    resultat = {'recopies': [], 'deja_la': [], 'differents': [], 'introuvables': [], 'refuses': []}
    manquants = []
    for entree in manifeste.get('fichiers', []):
        if not isinstance(entree, dict):
            continue
        relatif, empreinte, taille = entree.get('media'), str(entree.get('sha256', '')), entree.get('taille')
        cible = _chemin_dans_media(media, relatif)
        if cible is None or not isinstance(taille, int) or len(empreinte) != 64:
            resultat['refuses'].append(str(relatif))
            continue
        if os.path.lexists(cible):
            cle = 'deja_la' if _copie_valide(cible, empreinte, taille) is not None else 'differents'
            resultat[cle].append(relatif)
            continue
        contenu = None
        if archives.disponibles():
            try:
                contenu = _copie_valide(archives.chemin_reel(entree.get('archive') or ''), empreinte, taille)
            except archives.ErreurArchives:
                contenu = None
        manquants.append([entree, cible, contenu])

    a_chercher = [manquant for manquant in manquants if manquant[2] is None]
    if a_chercher and archives.disponibles():
        dossiers = []
        for relatif in manifeste.get('dossiers_archives') or []:
            try:
                dossiers.append(archives.chemin_reel(relatif))
            except archives.ErreurArchives:
                pass
        try:
            dossiers += [d for d in archives.dossiers_des_biens() if d not in dossiers]
        except Exception:  # noqa: BLE001 - base pas encore prête : on cherche sans elle
            journal.warning("Dossiers d'archives des biens illisibles dans la base")
        tailles = {entree['taille'] for entree, _, _ in a_chercher}
        # D'abord les dossiers des biens, puis (dernier recours) toutes les archives.
        for lieux in ([d for d in dossiers if d.is_dir()], [archives.racine().resolve()]):
            copies = archives.copies_par_empreinte(lieux, tailles)
            for manquant in a_chercher:
                entree = manquant[0]
                if manquant[2] is None and entree['sha256'] in copies:
                    manquant[2] = _copie_valide(copies[entree['sha256']], entree['sha256'], entree['taille'])
            if all(manquant[2] is not None for manquant in a_chercher):
                break

    for entree, cible, contenu in manquants:
        if contenu is None:
            resultat['introuvables'].append(entree['media'])
            continue
        cible.parent.mkdir(parents=True, exist_ok=True)
        try:
            descripteur = os.open(cible, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            resultat['differents'].append(entree['media'])
            continue
        with os.fdopen(descripteur, 'wb') as fichier:
            fichier.write(contenu)
        resultat['recopies'].append(entree['media'])
    return resultat


def creer_sauvegarde(maintenant=None, alleger=False):
    """Crée une sauvegarde datée dans le dossier des sauvegardes.

    Returns:
        (chemin, resultat) : resultat comme ecrire_archive().
    """
    if not disponible():
        raise ErreurSauvegarde(
            "Le dossier des sauvegardes n'est pas accessible : il doit être ajouté dans le "
            "docker-compose (voir GUIDE_INSTALLATION_NAS.md, section 9)."
        )
    maintenant = timezone.localtime(maintenant)
    base_nom = f"{PREFIXE}{maintenant:%Y-%m-%d_%H%M}"
    final = dossier() / f"{base_nom}.tar.gz"
    numero = 2
    while final.exists():
        final = dossier() / f"{base_nom}-{numero}.tar.gz"
        numero += 1

    # On écrit d'abord un fichier « .partiel », renommé seulement une fois
    # complet : une sauvegarde interrompue ne passe jamais pour valide.
    partiel = final.with_name(final.name + EXTENSION_PARTIELLE)
    try:
        resultat = ecrire_archive(partiel, alleger=alleger)
        os.replace(partiel, final)
    finally:
        if partiel.exists():
            partiel.unlink()
    _meme_proprietaire_que_le_dossier(final)
    return final, resultat


def _meme_proprietaire_que_le_dossier(fichier):
    """Le conteneur écrit en « root » : on redonne le fichier au propriétaire du dossier."""
    try:
        infos = dossier().stat()
        os.chown(fichier, infos.st_uid, infos.st_gid)
    except OSError:
        pass


def lister():
    """Les sauvegardes de l'application, de la plus récente à la plus ancienne."""
    if not dossier().is_dir():
        return []
    sauvegardes = []
    for fichier in dossier().iterdir():
        correspondance = MOTIF.match(fichier.name)
        if fichier.is_file() and correspondance:
            infos = fichier.stat()
            sauvegardes.append({
                # Ordre chronologique : date du nom, puis numéro (« -2 » = faite après).
                'ordre': (correspondance.group(1), int(correspondance.group(2) or 1)),
                'nom': fichier.name,
                'taille_ko': max(1, infos.st_size // 1024),
                'date': timezone.localtime(
                    datetime.datetime.fromtimestamp(infos.st_mtime, tz=datetime.timezone.utc)),
            })
    return sorted(sauvegardes, key=lambda s: s['ordre'], reverse=True)


def nettoyer(nombre_a_garder):
    """Supprime les plus anciennes sauvegardes de l'application au-delà du nombre gardé.

    Ne touche qu'aux fichiers nommés par l'application (MOTIF). Renvoie le
    nombre de fichiers supprimés.
    """
    nombre_a_garder = max(1, int(nombre_a_garder))
    supprimes = 0
    for sauvegarde in lister()[nombre_a_garder:]:
        (dossier() / sauvegarde['nom']).unlink()
        supprimes += 1
    return supprimes


def fichier(nom):
    """Chemin d'une sauvegarde existante, à partir de son nom (pour la télécharger)."""
    if not MOTIF.match(nom or ''):
        raise ErreurSauvegarde("Nom de sauvegarde invalide.")
    chemin = dossier() / nom
    if not chemin.is_file():
        raise ErreurSauvegarde("Sauvegarde introuvable.")
    return chemin


def executer(reglages=None):
    """Fait une sauvegarde, nettoie les anciennes et note le résultat dans les réglages.

    Utilisé par le planificateur (chaque nuit) et par le bouton de la page
    Réglages. Ne lève pas d'exception : renvoie (réussite, message).
    """
    from .models import Reglages

    reglages = reglages or Reglages.charger()
    maintenant = timezone.now()
    try:
        chemin, resultat = creer_sauvegarde(maintenant, alleger=reglages.sauvegarde_allegee)
        supprimes = nettoyer(reglages.sauvegarde_nombre_a_garder)
        reussite = True
        message = f"Sauvegarde {chemin.name} créée ({resultat['taille_ko']} Ko)."
        if resultat['nb_dans_les_archives']:
            message += (f" {resultat['nb_dans_les_archives']} justificatif(s) déjà dans les archives "
                        "des biens, non recopié(s).")
        if supprimes:
            message += f" {supprimes} ancienne(s) sauvegarde(s) supprimée(s)."
        journal.info(message)
    except Exception as erreur:  # noqa: BLE001 - tout échec doit être noté et visible
        reussite = False
        message = f"Échec de la sauvegarde : {erreur}"
        journal.exception("Échec de la sauvegarde")

    reglages.sauvegarde_derniere_tentative = maintenant
    if reussite:
        reglages.sauvegarde_derniere_reussite = maintenant
    reglages.sauvegarde_dernier_message = message
    reglages.save(update_fields=[
        'sauvegarde_derniere_tentative', 'sauvegarde_derniere_reussite', 'sauvegarde_dernier_message'])
    return reussite, message


def alerte(reglages=None):
    """Message d'alerte si les sauvegardes ne se font plus (None si tout va bien)."""
    from .models import Reglages

    reglages = reglages or Reglages.charger()
    if not reglages.sauvegarde_active:
        return "La sauvegarde automatique est désactivée (page Réglages)."
    if not disponible():
        return "Le dossier des sauvegardes n'est pas accessible : aucune sauvegarde ne peut être faite."
    derniere = reglages.sauvegarde_derniere_reussite
    if derniere is None:
        if reglages.sauvegarde_derniere_tentative:
            return f"Aucune sauvegarde réussie. {reglages.sauvegarde_dernier_message}"
        return None  # jamais tentée : la première arrive au prochain passage du planificateur
    if timezone.now() - derniere > RETARD_ALERTE:
        return (f"Dernière sauvegarde réussie le {timezone.localtime(derniere):%d/%m/%Y à %H:%M}. "
                f"{reglages.sauvegarde_dernier_message}")
    return None
