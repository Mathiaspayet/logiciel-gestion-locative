"""
E-mails envoyés par l'application, depuis la boîte Gmail de la personne.

- Quittances automatiques : pour chaque bail dont la case « Quittance
  automatique » est cochée, la quittance de la période en cours part le jour
  choisi du mois (Réglages), à l'heure des envois, vers le(s) locataire(s), avec
  une copie cachée à la personne. Rattrapage pendant 10 jours si le NAS était
  éteint ; jamais deux fois la même période.
- Rappels : chaque semaine, un récapitulatif des points à traiter (les mêmes
  alertes que l'outil lister_alertes de Claude), seulement s'il y en a.
- À la demande : quittance envoyée par Claude (outil envoyer_quittance), e-mail
  de test (page Réglages).

Le planificateur (core/planificateur.py) appelle tour() chaque minute. Chaque
envoi est noté dans le journal EnvoiEmail, réussi ou non.

Le mot de passe d'application Google est enregistré CHIFFRÉ dans la base, avec
une clé tirée de la clé secrète de l'application (DJANGO_SECRET_KEY, dans le
.env) : une sauvegarde de la base ne suffit pas pour le lire.
"""
import base64
import datetime
import hashlib
import logging
import smtplib
import socket
from email.utils import formataddr

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.utils import timezone

journal = logging.getLogger(__name__)

RATTRAPAGE = datetime.timedelta(days=10)
PAUSE_APRES_ECHEC = datetime.timedelta(hours=6)
ESSAIS_MAX = 3


class ErreurEnvoi(Exception):
    """Erreur expliquée en français."""


# --------------------------------------------------------------------------- mot de passe chiffré

def _fernet():
    from cryptography.fernet import Fernet

    cle = hashlib.sha256(f"gestion-locative.email:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(cle))


def chiffrer(mot_de_passe):
    return _fernet().encrypt(mot_de_passe.encode()).decode('ascii')


def dechiffrer(jeton):
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(jeton.encode('ascii')).decode()
    except (InvalidToken, ValueError):
        raise ErreurEnvoi(
            "Le mot de passe d'envoi ne peut plus être lu (la clé secrète de l'application a changé) : "
            "saisissez-le à nouveau dans Réglages."
        )


def cle_secrete_publique():
    """Vrai si l'application tourne avec la clé de secours du dépôt (chiffrement sans effet)."""
    return settings.SECRET_KEY.startswith('django-insecure-')


def configure(reglages):
    return bool(reglages.email_adresse and reglages.email_mot_de_passe)


# --------------------------------------------------------------------------- envoi

def _message_erreur(erreur, serveur=''):
    if isinstance(erreur, (socket.gaierror, ConnectionRefusedError, TimeoutError, socket.timeout)):
        return (f"Le serveur d'envoi {serveur} est injoignable : vérifiez la connexion Internet du NAS "
                "et le nom du serveur (smtp.gmail.com pour Gmail).")
    if isinstance(erreur, smtplib.SMTPAuthenticationError):
        return ("Gmail refuse la connexion : vérifiez l'adresse et le mot de passe d'application "
                "(16 lettres, créé sur la page « Mots de passe des applications » du compte Google).")
    if isinstance(erreur, (OSError, smtplib.SMTPException)):
        return f"Envoi impossible ({erreur.__class__.__name__}) : {erreur}"
    return str(erreur)


def envoyer(reglages, destinataires, sujet, texte, *, type_envoi, pieces_jointes=(), copie_cachee=(),
            bail=None, periode=None, automatique=False):
    """Envoie un e-mail et le note dans le journal. Ne lève pas d'exception.

    pieces_jointes : liste de (nom, contenu, type MIME).
    Returns:
        EnvoiEmail
    """
    from .models import EnvoiEmail

    envoi = EnvoiEmail(type_envoi=type_envoi, bail=bail, periode=periode, sujet=sujet[:300],
                       destinataires=", ".join(destinataires), automatique=automatique)
    try:
        if not configure(reglages):
            raise ErreurEnvoi("L'envoi d'e-mails n'est pas réglé (page Réglages, section E-mails).")
        if not destinataires:
            raise ErreurEnvoi("Aucun destinataire.")
        connexion = get_connection(
            host=reglages.email_serveur, port=reglages.email_port, username=reglages.email_adresse,
            password=dechiffrer(reglages.email_mot_de_passe), use_tls=True, timeout=30,
        )
        message = EmailMessage(
            subject=sujet, body=texte, to=list(destinataires), bcc=list(copie_cachee),
            from_email=formataddr((reglages.email_nom_expediteur or '', reglages.email_adresse)),
            connection=connexion,
        )
        for nom, contenu, type_mime in pieces_jointes:
            message.attach(nom, contenu, type_mime)
        message.send()
        envoi.reussi = True
        journal.info("E-mail envoyé : %s → %s", sujet, envoi.destinataires)
    except Exception as erreur:  # noqa: BLE001 - tout échec doit être noté et visible
        envoi.erreur = _message_erreur(erreur, reglages.email_serveur)
        journal.warning("E-mail non envoyé (%s) : %s", sujet, envoi.erreur)
    envoi.save()
    return envoi


def envoyer_test(reglages):
    return envoyer(
        reglages, [reglages.email_adresse], "Gestion locative : e-mail de test",
        "Bonjour,\n\nSi vous lisez ce message, l'application sait envoyer des e-mails "
        "(quittances automatiques et rappels).\n",
        type_envoi='TEST',
    )


# --------------------------------------------------------------------------- quittances

def periode_en_cours(bail, jour):
    """Début de la période de paiement (mois ou trimestre compté depuis l'entrée) qui contient « jour »."""
    from dateutil.relativedelta import relativedelta

    depart = datetime.date(bail.date_debut.year, bail.date_debut.month, 1)
    ecart = (jour.year * 12 + jour.month) - (depart.year * 12 + depart.month)
    if ecart < 0:
        return None
    if bail.frequence_paiement == 'TRIMESTRIEL':
        ecart -= ecart % 3
    return depart + relativedelta(months=ecart)


def date_prevue(reglages, periode):
    """Moment d'envoi de la quittance d'une période : le jour choisi de son premier mois."""
    return timezone.make_aware(datetime.datetime.combine(
        periode.replace(day=reglages.quittances_jour), reglages.envois_heure))


def _email_locataires(bail):
    return [o.email for o in bail.occupants.all() if o.role == 'LOCATAIRE' and o.email]


def _prenoms(bail):
    prenoms = [o.prenom or o.nom for o in bail.occupants.all() if o.role == 'LOCATAIRE']
    if len(prenoms) > 1:
        return ", ".join(prenoms[:-1]) + " et " + prenoms[-1]
    return prenoms[0] if prenoms else "Madame, Monsieur"


def _euros(montant):
    entier, decimales = f"{montant:,.2f}".split('.')
    return f"{entier.replace(',', ' ')},{decimales} €"


class _Remplacement(dict):
    def __missing__(self, cle):
        return "{" + cle + "}"


def envoyer_quittance(bail, periode, reglages, automatique=False):
    """Fabrique et envoie la quittance d'une période ; l'archive si l'envoi a réussi.

    Returns:
        EnvoiEmail
    """
    from . import archives, documents
    from .models import EnvoiEmail

    def echec(message):
        envoi = EnvoiEmail(type_envoi='QUITTANCE', bail=bail, periode=periode, automatique=automatique,
                           sujet=f"Quittance de loyer {periode:%m/%Y} - {bail.local.immeuble.nom} "
                                 f"porte {bail.local.numero_porte}", erreur=message)
        envoi.save()
        journal.warning("Quittance non envoyée (bail %s, %s) : %s", bail.pk, periode, message)
        return envoi

    if not _email_locataires(bail):
        return echec("Aucun e-mail de locataire enregistré pour ce bail (onglet Occupants).")
    try:
        document = documents.produire_document(
            {'type': 'quittance', 'bail_id': bail.pk, 'mois': [periode.strftime('%Y-%m')]})
    except documents.ErreurDocument as erreur:
        return echec(str(erreur))

    montants = document['resume']['periodes'][0]
    debut = datetime.date.fromisoformat(montants['du'])
    fin = datetime.date.fromisoformat(montants['au'])
    immeuble = bail.local.immeuble
    logement = f"{immeuble.nom}, porte {bail.local.numero_porte} ({immeuble.adresse.strip()}, " \
               f"{immeuble.code_postal} {immeuble.ville})"
    signature = reglages.email_nom_expediteur or (immeuble.proprietaire.nom if immeuble.proprietaire else '')
    texte = (reglages.quittances_message or '').format_map(_Remplacement(
        prenoms=_prenoms(bail), periode=f"{debut:%d/%m/%Y} au {fin:%d/%m/%Y}", logement=logement,
        montant=_euros(float(montants['total'])), signature=signature,
    ))
    envoi = envoyer(
        reglages, _email_locataires(bail),
        f"Quittance de loyer du {debut:%d/%m/%Y} au {fin:%d/%m/%Y} - {immeuble.nom}", texte,
        type_envoi='QUITTANCE', bail=bail, periode=periode, automatique=automatique,
        pieces_jointes=[(document['nom_fichier'], document['pdf'], 'application/pdf')],
        copie_cachee=[reglages.email_adresse] if reglages.quittances_copie and reglages.email_adresse else [],
    )
    if envoi.reussi:
        # Copie dans la liste « Documents générés » du bail
        documents.conserver({'type': 'quittance', 'bail_id': bail.pk, 'mois': [periode.strftime('%Y-%m')]},
                            document, source='EMAIL')
    if envoi.reussi and reglages.quittances_archiver and immeuble.dossier_archives:
        try:
            envoi.chemin_archive = archives.enregistrer_nouveau_fichier(
                immeuble, document['nom_fichier'], document['pdf'],
                annee=document['date_document'].year, type_archive='locataires')
            envoi.save(update_fields=['chemin_archive'])
        except archives.ErreurArchives as erreur:
            journal.warning("Quittance envoyée mais non archivée : %s", erreur)
    return envoi


def quittances_a_envoyer(reglages, maintenant=None):
    """(bail, début de période) des quittances automatiques à envoyer maintenant."""
    from .models import Bail

    if not configure(reglages):
        return []
    maintenant = timezone.localtime(maintenant)
    a_envoyer = []
    baux = Bail.objects.filter(quittance_auto=True, actif=True).select_related('local__immeuble')
    for bail in baux.prefetch_related('occupants'):
        periode = periode_en_cours(bail, maintenant.date())
        if periode is None:
            continue
        prevue = date_prevue(reglages, periode)
        if not prevue <= maintenant < prevue + RATTRAPAGE:
            continue
        if bail.date_fin and bail.date_fin < periode:
            continue
        envois = bail.envois.filter(type_envoi='QUITTANCE', periode=periode)
        if envois.filter(reussi=True).exists():
            continue
        echecs = envois.filter(reussi=False)
        if echecs.count() >= ESSAIS_MAX or echecs.filter(cree_le__gt=maintenant - PAUSE_APRES_ECHEC).exists():
            continue
        a_envoyer.append((bail, periode))
    return a_envoyer


def prochaine_quittance(bail, reglages, maintenant=None):
    """Date prévue du prochain envoi automatique de ce bail (pour l'affichage)."""
    from dateutil.relativedelta import relativedelta

    maintenant = timezone.localtime(maintenant)
    periode = periode_en_cours(bail, maintenant.date()) or datetime.date(
        bail.date_debut.year, bail.date_debut.month, 1)
    pas = relativedelta(months=3 if bail.frequence_paiement == 'TRIMESTRIEL' else 1)
    for _ in range(3):
        prevue = date_prevue(reglages, periode)
        deja = bail.envois.filter(type_envoi='QUITTANCE', periode=periode, reussi=True).exists()
        if not deja and maintenant < prevue + RATTRAPAGE:
            return max(prevue, maintenant)
        periode += pas
    return None


# --------------------------------------------------------------------------- rappels

def derniere_echeance_hebdo(jour_semaine, heure, maintenant):
    """Dernier passage du jour et de l'heure choisis (cette semaine ou la précédente)."""
    prevue = maintenant.replace(hour=heure.hour, minute=heure.minute, second=0, microsecond=0)
    prevue -= datetime.timedelta(days=(maintenant.weekday() - jour_semaine) % 7)
    if prevue > maintenant:
        prevue -= datetime.timedelta(days=7)
    return prevue


def rappels_dus(reglages, maintenant=None):
    if not (reglages.rappels_actifs and configure(reglages)):
        return False
    maintenant = timezone.localtime(maintenant)
    echeance = derniere_echeance_hebdo(reglages.rappels_jour, reglages.envois_heure, maintenant)
    if reglages.rappels_dernier_envoi and reglages.rappels_dernier_envoi >= echeance:
        return False
    essai = reglages.rappels_derniere_tentative
    return essai is None or essai < echeance or essai < maintenant - PAUSE_APRES_ECHEC


def texte_des_rappels(alertes, adresse_publique=''):
    lignes = []
    for alerte in alertes:
        lieu = " ".join(filter(None, [alerte.get('immeuble'), f"porte {alerte['porte']}" if alerte.get('porte') else '']))
        lignes.append(f"- {lieu + ' : ' if lieu else ''}{alerte['message']}")
    texte = "Bonjour,\n\nVoici les points à traiter dans la gestion locative :\n\n" + "\n".join(lignes)
    if adresse_publique:
        texte += f"\n\nApplication : {adresse_publique.rstrip('/')}/app/"
    texte += "\n\nVous pouvez aussi demander à Claude : « Qu'est-ce qui demande mon attention ? »\n"
    return texte


def envoyer_rappels(reglages, maintenant=None):
    """Envoie le récapitulatif s'il y a des alertes. Renvoie l'EnvoiEmail, ou None si rien à signaler."""
    from . import mcp_outils

    maintenant = maintenant or timezone.now()
    reglages.rappels_derniere_tentative = maintenant
    alertes = mcp_outils.lister_alertes(None)['alertes']
    envoi = None
    if alertes:
        envoi = envoyer(reglages, [reglages.email_adresse],
                        f"Gestion locative : {len(alertes)} point(s) à traiter",
                        texte_des_rappels(alertes, reglages.adresse_publique),
                        type_envoi='RAPPELS', automatique=True)
    if envoi is None or envoi.reussi:
        reglages.rappels_dernier_envoi = maintenant
    reglages.save(update_fields=['rappels_derniere_tentative', 'rappels_dernier_envoi'])
    return envoi


# --------------------------------------------------------------------------- planificateur

def tour(reglages, maintenant=None):
    """Un passage du planificateur : quittances automatiques dues, puis rappels."""
    for bail, periode in quittances_a_envoyer(reglages, maintenant):
        envoyer_quittance(bail, periode, reglages, automatique=True)
    if rappels_dus(reglages, maintenant):
        envoyer_rappels(reglages, maintenant)
