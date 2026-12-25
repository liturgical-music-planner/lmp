"""Actions sur plusieurs lignes cochées d'une liste (`socle/_lot.html`)."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import ngettext


def coches(request, liste):
    """Les objets cochés, parmi ceux que `liste` permet."""
    return list(liste.filter(pk__in=[v for v in request.POST.getlist("ids") if v.isdecimal() and len(v) < 10]))


def retour_de(request, defaut):
    """La liste d'où l'on vient, avec sa recherche et sa page."""
    url = request.POST.get("retour") or request.META.get("HTTP_REFERER", "")
    sur = url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    return url if url and sur else defaut


def confirmer(request, titre, bouton, defaut, detail=""):
    """None si la demande est confirmée ; sinon la page de confirmation, qui la renvoie telle quelle."""
    if request.POST.get("confirme"):
        return None
    champs = [(n, v) for n, liste in request.POST.lists() if n not in ("csrfmiddlewaretoken", "retour") for v in liste]
    retour = retour_de(request, defaut)
    champs += [("confirme", "1"), ("retour", retour)]
    contexte = {"titre": titre, "bouton": bouton, "detail": detail, "champs": champs, "retour": retour}
    return render(request, "socle/supprimer.html", contexte)


def bilan(request, defaut, faits, ignores=None):
    """Dit combien de lignes ont été traitées, et combien ignorées, pour quel motif."""
    if faits:  # « lot-fait » : la sélection gardée par le navigateur est vidée
        messages.success(request, ngettext("%d élément traité.", "%d éléments traités.", faits) % faits, extra_tags="lot-fait")
    for motif, n in (ignores or {}).items():
        messages.warning(request, ngettext("%(n)d élément ignoré : %(motif)s.", "%(n)d éléments ignorés : %(motif)s.", n) % {"n": n, "motif": motif})
    return redirect(retour_de(request, defaut))


def refuser(request, defaut, texte=""):
    messages.error(request, texte or _("Choisissez ce qu'il faut appliquer."))
    return redirect(retour_de(request, defaut))
