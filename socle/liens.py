from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode


class Generateur(PasswordResetTokenGenerator):
    def _make_hash_value(self, user, timestamp):
        # Nommer un administrateur périme les liens déjà donnés : ils ouvriraient un compte devenu plus puissant.
        return super()._make_hash_value(user, timestamp) + ("administrateur" if user.is_superuser else "")


generateur = Generateur()


def chemin_acces(utilisateur):
    """Lien pour choisir son mot de passe : activation ou réinitialisation.

    Il expire (PASSWORD_RESET_TIMEOUT) et cesse de marcher dès que le mot de passe
    ou l'email change, ou que la personne se connecte.
    """
    return reverse(
        "password_reset_confirm",
        args=[urlsafe_base64_encode(force_bytes(utilisateur.pk)), generateur.make_token(utilisateur)],
    )
