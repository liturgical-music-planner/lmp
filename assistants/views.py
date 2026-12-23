"""Pages : réglage expérimental (administrateurs), jetons et assistants autorisés (chacun les siens)."""

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from socle import versions
from socle.droits import journaliser
from socle.models import Instance
from socle.views import formulaire, onglets_reglages

from .acces import applications, creer_jeton, retirer
from .forms import ExperimentalForm, JetonForm
from .models import Jeton


def experimental(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if not versions.experimental():
        raise Http404
    form = ExperimentalForm(request.POST or None, instance=Instance.objects.get())
    if form.is_valid():
        form.save()
        messages.success(request, _("Réglages enregistrés."))
        return redirect("reglages_experimental")
    contexte = {"form": form, "onglets": onglets_reglages(request.user, "experimental"), "point": settings.POINT_MCP}
    return render(request, "assistants/experimental.html", contexte)


@never_cache
def assistants(request):
    instance = Instance.objects.get()
    if not (instance.mcp_actif or instance.oauth):
        raise Http404
    contexte = {
        "point": settings.POINT_MCP, "jetons": Jeton.objects.filter(compte=request.user), "applications": applications(request.user),
        "retour": resolve_url("profil"),
    }
    return render(request, "assistants/assistants.html", contexte)


@sensitive_post_parameters()
@never_cache
def jeton_creer(request):
    if not Instance.objects.get().mcp_actif:
        raise Http404
    form = JetonForm(request.POST or None, compte=request.user)
    if not form.is_valid():
        return formulaire(request, form, _("Nouveau jeton"), "assistants", bouton=_("Créer"))
    # Montré dans cette seule réponse : ni enregistré, ni mis en message, ni dans une adresse.
    clair = creer_jeton(form.instance)
    return render(request, "assistants/jeton.html", {"clair": clair, "jeton": form.instance, "point": settings.POINT_MCP, "retour": resolve_url("assistants")})


def _retour():
    """La liste peut avoir disparu entre-temps (réglage éteint) : révoquer reste possible."""
    instance = Instance.objects.get()
    return redirect("assistants" if instance.mcp_actif or instance.oauth else "profil")


@require_POST
def jeton_revoquer(request, pk):
    get_object_or_404(Jeton, pk=pk, compte=request.user).delete()
    messages.success(request, _("Jeton révoqué."))
    return _retour()


@require_POST
def application_revoquer(request, pk):
    application = get_object_or_404(applications(request.user), pk=pk)
    retirer(request.user, application=application)
    journaliser(request.user, gettext_lazy("Assistant retiré"), application.name, module="assistants")
    messages.success(request, _("Accès retiré."))
    return _retour()
