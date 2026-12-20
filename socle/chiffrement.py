"""Chiffrement des secrets qu'il faut relire (la clé TOTP) : Fernet, clé dérivée de SECRET_KEY, anciennes clés de SECRET_KEY_FALLBACKS acceptées."""

import base64

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings


def _fernet():
    return MultiFernet(
        [
            Fernet(base64.urlsafe_b64encode(HKDF(SHA256(), 32, salt=b"socle.chiffrement", info=b"totp").derive(cle.encode())))
            for cle in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
        ]
    )


def chiffrer(texte):
    return _fernet().encrypt(texte.encode()).decode() if texte else ""


def dechiffrer(valeur):
    """None si la valeur est vide ou indéchiffrable (clé changée, donnée abîmée)."""
    try:
        return _fernet().decrypt(valeur.encode()).decode()
    except InvalidToken:
        return None
