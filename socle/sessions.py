"""Sessions en base, sans la clé : seul son SHA-256 est enregistré, une copie de la base n'ouvre aucune session."""

from base64 import b85encode
from hashlib import sha256

from django.contrib.sessions.backends import db
from django.utils import timezone


def empreinte(cle):
    return b85encode(sha256(cle.encode()).digest()).decode()  # 40 caractères, la taille de la colonne


# Limite : seules les méthodes synchrones sont couvertes (WSGI) ; ajouter les variantes `a...` si l'application passe en ASGI.
class SessionStore(db.SessionStore):
    def _get_session_from_db(self):
        session = self.model.objects.filter(session_key=empreinte(self.session_key), expire_date__gt=timezone.now()).first()
        if session is None:
            self._session_key = None
        return session

    def exists(self, session_key):
        return super().exists(empreinte(session_key))

    def create_model_instance(self, data):
        session = super().create_model_instance(data)
        session.session_key = empreinte(session.session_key)
        return session

    def delete(self, session_key=None):
        if cle := session_key or self.session_key:
            super().delete(empreinte(cle))
