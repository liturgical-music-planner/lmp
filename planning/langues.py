"""Option « offices en plusieurs langues » : éteinte, tout office créé prend la langue unique des réglages."""

from contextvars import ContextVar

from socle.models import Instance

_memoire = ContextVar("langues_offices", default=None)


def plusieurs_langues():
    """Lu en base une fois par page : le nom de chaque office affiché en dépend."""
    memoire = _memoire.get()
    if memoire and "active" in memoire:
        return memoire["active"]
    active = bool(Instance.objects.values_list("langues_offices", flat=True).first())
    if memoire is not None:
        memoire["active"] = active
    return active


def une_lecture_par_page(get_response):
    def middleware(request):
        jeton = _memoire.set({})
        try:
            return get_response(request)
        finally:
            _memoire.reset(jeton)

    return middleware
