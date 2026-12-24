"""Pages des administrateurs : réglage expérimental, et assistants autorisés (chacun les siens)."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from socle import versions
from socle.droits import journaliser
from socle.models import Instance, Journal
from socle.views import onglets_reglages

from .acces import applications, retirer, tout_retirer
from .forms import ExperimentalForm


def experimental(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if not versions.experimental():
        raise Http404
    form = ExperimentalForm(request.POST or None, instance=Instance.objects.get())
    if form.is_valid():
        instance = form.save()
        if "mcp" in form.changed_data and not instance.mcp:
            tout_retirer()
            journaliser(request.user, gettext_lazy("Connecteur MCP éteint"), instance, gettext_lazy("Accès de tous les assistants retirés"), niveau=Journal.Niveau.WARNING, module="assistants")
        messages.success(request, _("Réglages enregistrés."))
        return redirect("reglages_experimental")
    contexte = {"form": form, "onglets": onglets_reglages(request.user, "experimental"), "point": settings.POINT_MCP}
    return render(request, "assistants/experimental.html", contexte)


@never_cache
def assistants(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if not Instance.objects.get().mcp_actif:
        raise Http404
    contexte = {"point": settings.POINT_MCP, "applications": applications(request.user), "retour": resolve_url("profil")}
    return render(request, "assistants/assistants.html", contexte)


def _retour():
    """La liste peut avoir disparu entre-temps (réglage éteint) : révoquer reste possible."""
    return redirect("assistants" if Instance.objects.get().mcp_actif else "profil")


@require_POST
def application_revoquer(request, pk):
    if not request.user.is_superuser:
        raise PermissionDenied
    application = get_object_or_404(applications(request.user), pk=pk)
    retirer(request.user, application=application)
    journaliser(request.user, gettext_lazy("Assistant retiré"), application.name, module="assistants")
    messages.success(request, _("Accès retiré."))
    return _retour()
