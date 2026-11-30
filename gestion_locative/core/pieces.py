"""
Factures reçues : envoi depuis le téléphone, lecture par Claude, classement.

1. La personne photographie une facture (ou choisit un PDF, ou le relevé
   bancaire en CSV) dans la page
   Factures de l'application : enregistrer_piece() la range dans la « boîte de
   réception » (modèle PieceRecue, fichier dans le dossier des justificatifs).
2. Claude, avec le connecteur, liste les pièces à traiter et les regarde :
   images_pour_claude() lui envoie une image allégée (et, pour un PDF, le texte
   et l'image des pages).
3. Claude propose le classement à la personne puis l'enregistre (outil
   classer_facture, dans mcp_outils.py) : dépense et/ou charge fiscale avec le
   justificatif, copie dans le dossier d'archives du bien, mémoire du fournisseur.
"""
import hashlib
import io
import logging
import os
from pathlib import Path

from django.core.files.base import ContentFile

journal = logging.getLogger(__name__)

EXTENSIONS_IMAGES = ('.jpg', '.jpeg', '.png', '.webp')
# Export « tableur » d'un relevé bancaire : lu comme du texte.
EXTENSIONS_TEXTE = ('.csv',)
EXTENSIONS_ACCEPTEES = EXTENSIONS_IMAGES + ('.pdf',) + EXTENSIONS_TEXTE
TAILLE_MAX = 20 * 1024 * 1024  # 20 Mo, comme l'écriture dans les archives

# Claude réduit de toute façon les images au-delà d'environ 1 600 pixels de
# côté : inutile d'envoyer plus (et la réponse reste légère).
COTE_MAX_CLAUDE = 1568
QUALITE_JPEG = 85
PAGES_PDF_PAR_LECTURE = 3
TEXTE_PDF_MAX = 20000
COTE_MINIATURE = 360


class ErreurPiece(Exception):
    """Erreur expliquée en français (affichée à la personne ou à Claude)."""


def _extension(nom):
    return Path(nom or '').suffix.lower()


def verifier_contenu(nom, contenu):
    """Contrôle le format réel du fichier (pas seulement son nom)."""
    extension = _extension(nom)
    if extension not in EXTENSIONS_ACCEPTEES:
        raise ErreurPiece(
            f"« {nom} » : format non pris en charge. Envoyez une photo (JPG, PNG), un PDF "
            "ou un relevé bancaire en CSV."
        )
    if not contenu:
        raise ErreurPiece(f"« {nom} » est vide.")
    if len(contenu) > TAILLE_MAX:
        raise ErreurPiece(f"« {nom} » est trop lourd (20 Mo maximum).")
    if extension == '.pdf':
        if not contenu.lstrip()[:5].startswith(b'%PDF'):
            raise ErreurPiece(f"« {nom} » n'est pas un PDF valide.")
        return
    if extension in EXTENSIONS_TEXTE:
        if b'\x00' in contenu:
            raise ErreurPiece(f"« {nom} » n'est pas un fichier texte (CSV) lisible.")
        return
    from PIL import Image
    try:
        with Image.open(io.BytesIO(contenu)) as image:
            image.verify()
    except Exception:
        raise ErreurPiece(f"« {nom} » n'est pas une image lisible.")


def empreinte(contenu):
    return hashlib.sha256(contenu).hexdigest()


def enregistrer_piece(fichier_envoye, note=''):
    """Range un fichier envoyé dans la boîte de réception.

    Returns:
        (piece, deja_recue) : deja_recue est la pièce existante si le même
        fichier a déjà été envoyé (rien n'est alors créé : piece vaut None).
    """
    from .models import PieceRecue

    nom = os.path.basename(fichier_envoye.name or 'piece')
    contenu = fichier_envoye.read()
    verifier_contenu(nom, contenu)
    signature = empreinte(contenu)
    deja = PieceRecue.objects.filter(empreinte=signature).first()
    if deja:
        return None, deja

    extension = '.jpg' if _extension(nom) == '.jpeg' else _extension(nom)
    piece = PieceRecue(nom_origine=nom[:255], empreinte=signature, taille=len(contenu),
                       note=(note or '').strip()[:300])
    piece.fichier.save(f"piece_{signature[:12]}{extension}", ContentFile(contenu), save=False)
    piece.save()
    journal.info("Pièce reçue : %s (%s Ko)", nom, len(contenu) // 1024)
    return piece, None


def lire_contenu(piece):
    with piece.fichier.open('rb') as fichier:
        return fichier.read()


def texte_du_fichier(contenu):
    """Texte d'un CSV : UTF-8 si possible, sinon l'encodage Windows des banques."""
    try:
        return contenu.decode('utf-8-sig')
    except UnicodeDecodeError:
        return contenu.decode('cp1252', errors='replace')


# --------------------------------------------------------------------------- images

def _image_en_jpeg(image, cote_max):
    """Image redressée (orientation du téléphone), réduite, en JPEG."""
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(image)
    if image.mode not in ('RGB', 'L'):
        fond = Image.new('RGB', image.size, 'white')
        if image.mode in ('RGBA', 'LA', 'P'):
            image = image.convert('RGBA')
            fond.paste(image, mask=image.split()[-1])
        else:
            fond.paste(image.convert('RGB'))
        image = fond
    image.thumbnail((cote_max, cote_max))
    sortie = io.BytesIO()
    image.save(sortie, 'JPEG', quality=QUALITE_JPEG, optimize=True)
    return sortie.getvalue()


def _ouvrir_pdf(contenu):
    import pypdfium2 as pdfium
    try:
        return pdfium.PdfDocument(contenu)
    except Exception:
        raise ErreurPiece("Ce PDF ne peut pas être ouvert (fichier abîmé ou protégé par un mot de passe).")


def _page_pdf_en_image(document, index, cote_max):
    page = document[index]
    largeur, hauteur = page.get_size()
    echelle = min(cote_max / max(largeur, hauteur, 1), 4)
    return page.render(scale=echelle).to_pil()


def _tronquer(texte):
    if len(texte) > TEXTE_PDF_MAX:
        return texte[:TEXTE_PDF_MAX] + "\n[... texte tronqué ...]"
    return texte


def images_pour_claude(piece, page=1, avec_images=True):
    """Ce que Claude regarde : images JPEG allégées, et le texte d'un PDF ou d'un CSV.

    avec_images=False : seulement le texte (suffit pour un relevé bancaire en PDF).

    Returns:
        dict: images (liste de bytes JPEG), pages_total, pages_montrees, texte
    """
    from PIL import Image

    contenu = lire_contenu(piece)
    if piece.est_texte:
        return {'images': [], 'pages_total': 1, 'pages_montrees': [1],
                'texte': _tronquer(texte_du_fichier(contenu).strip()) or None}
    if not piece.est_pdf:
        with Image.open(io.BytesIO(contenu)) as image:
            return {'images': [_image_en_jpeg(image, COTE_MAX_CLAUDE)], 'pages_total': 1,
                    'pages_montrees': [1], 'texte': None}

    document = _ouvrir_pdf(contenu)
    try:
        total = len(document)
        if total == 0:
            raise ErreurPiece("Ce PDF ne contient aucune page.")
        if not 1 <= page <= total:
            raise ErreurPiece(f"page : le PDF a {total} page(s).")
        montrees = list(range(page, min(total, page + PAGES_PDF_PAR_LECTURE - 1) + 1)) if avec_images else []
        images = [_image_en_jpeg(_page_pdf_en_image(document, numero - 1, COTE_MAX_CLAUDE), COTE_MAX_CLAUDE)
                  for numero in montrees]
        textes = []
        for index in range(total):
            texte = document[index].get_textpage().get_text_bounded().strip()
            if texte:
                textes.append(f"--- Page {index + 1} ---\n{texte}")
        texte = "\n".join(textes)
    finally:
        document.close()
    return {'images': images, 'pages_total': total, 'pages_montrees': montrees, 'texte': _tronquer(texte) or None}


def miniature(piece):
    """Petite image JPEG pour la liste de la page Factures."""
    from PIL import Image

    if piece.est_texte:
        raise ErreurPiece("Pas de miniature pour un fichier texte.")
    contenu = lire_contenu(piece)
    if piece.est_pdf:
        document = _ouvrir_pdf(contenu)
        try:
            image = _page_pdf_en_image(document, 0, COTE_MINIATURE)
        finally:
            document.close()
        return _image_en_jpeg(image, COTE_MINIATURE)
    with Image.open(io.BytesIO(contenu)) as image:
        return _image_en_jpeg(image, COTE_MINIATURE)


# --------------------------------------------------------------------------- archives

def nom_archive(piece, date, fournisseur, libelle, montant):
    """« 2026-11-28 Fournisseur - Libellé - 123,45 €.pdf » (extension d'origine).

    Le fournisseur n'est pas répété si le libellé commence déjà par son nom
    (« EDF - Électricité » donne « EDF - Électricité », pas « EDF - EDF - ... »).
    """
    fournisseur = fournisseur.strip()
    libelle = (libelle or '').strip()
    if libelle.lower().startswith(fournisseur.lower()):
        libelle = libelle[len(fournisseur):].lstrip(' -–:,')
    montant_texte = f"{montant:.2f}".replace('.', ',')
    morceaux = [f"{date:%Y-%m-%d} {fournisseur}"]
    if libelle:
        morceaux.append(libelle)
    morceaux.append(f"{montant_texte} €")
    return " - ".join(morceaux) + _extension(piece.fichier.name)
