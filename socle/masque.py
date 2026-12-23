"""Jetons des liens publics : ils ouvrent l'accès, jamais en clair dans un journal.

Sans import de modèle : les réglages du journal serveur chargent ce module avant les applications.
"""

import logging
import re

# Ce qui suit ces préfixes dans un chemin est un jeton (voir les urls.py).
JETONS = re.compile(r"""(/(?:access|report|feed)/|/password/set/[^/\s'"]+/)[^/\s'"?]+?(?=\.ics|[/\s'"?]|$)""")


PERSONNELS = re.compile(r"lmp_[\w-]{20,}")  # jetons d'assistants (assistants/acces.py), où qu'ils soient


def masquer(texte):
    return JETONS.sub(r"\1***", PERSONNELS.sub("lmp_***", texte))


class MasquerJetons(logging.Filter):
    def filter(self, record):
        trouvee = getattr(getattr(record, "request", None), "resolver_match", None)
        jetons = [v for k, v in trouvee.kwargs.items() if k in ("jeton", "token")] if trouvee else []

        def propre(texte):
            texte = masquer(texte)
            for jeton in jetons:  # cité hors d'un chemin, par exemple par le message d'une exception
                texte = texte.replace(jeton, "***")
            return texte

        record.msg, record.args = propre(record.getMessage()), None
        if record.exc_info:
            record.exc_text = propre(record.exc_text or logging.Formatter().formatException(record.exc_info))
        if record.stack_info:
            record.stack_info = propre(record.stack_info)
        return True
