"""Liens privés, utilisables sans se connecter. Seule leur empreinte est gardée : un lien perdu se remplace."""

from hashlib import sha256
from secrets import token_urlsafe

from django.db.models import Q
from django.utils.timezone import now

from .models import Lien


def empreinte(jeton):
    return sha256(jeton.encode()).hexdigest()


def creer(nature, expire=None, **titulaire):
    """Remplace l'éventuel lien précédent, qui cesse de marcher."""
    jeton = token_urlsafe(32)
    Lien.objects.update_or_create(
        nature=nature, **titulaire, defaults={"empreinte": empreinte(jeton), "expire": expire, "cree": now()}
    )
    return jeton


def trouver(jeton):
    valables = Lien.objects.filter(Q(expire=None) | Q(expire__gt=now())).exclude(personne__is_active=False)
    return valables.filter(empreinte=empreinte(jeton)).select_related("personne", "exterieur").first()
