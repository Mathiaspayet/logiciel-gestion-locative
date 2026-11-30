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
"""
import datetime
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


def ecrire_archive(destination, base=None):
    """Écrit l'archive (base + justificatifs) à l'emplacement donné.

    La copie de la base passe par l'API de sauvegarde de SQLite : elle reste
    correcte même si l'application écrit au même moment.

    Returns:
        dict: nb_justificatifs, taille_ko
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

        nb_justificatifs = 0
        with tarfile.open(destination, 'w:gz') as archive:
            archive.add(copie, arcname='db.sqlite3')
            if media.is_dir():
                archive.add(media, arcname='media')
                nb_justificatifs = sum(1 for f in media.rglob('*') if f.is_file())

    return {'nb_justificatifs': nb_justificatifs, 'taille_ko': max(1, destination.stat().st_size // 1024)}


def creer_sauvegarde(maintenant=None):
    """Crée une sauvegarde datée dans le dossier des sauvegardes. Renvoie son chemin."""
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
        ecrire_archive(partiel)
        os.replace(partiel, final)
    finally:
        if partiel.exists():
            partiel.unlink()
    _meme_proprietaire_que_le_dossier(final)
    return final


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
        chemin = creer_sauvegarde(maintenant)
        supprimes = nettoyer(reglages.sauvegarde_nombre_a_garder)
        reussite = True
        message = f"Sauvegarde {chemin.name} créée ({max(1, chemin.stat().st_size // 1024)} Ko)."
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
