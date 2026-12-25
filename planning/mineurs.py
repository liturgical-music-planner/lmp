"""Autorisation des responsables d'un mineur : dépôt, ouverture (journalisée), retrait, modèle à imprimer.

Le blocage lui-même est `planning.models.motif_blocage`, appelé par toutes les voies de planification.
"""

from importlib import import_module

from django import forms
from django.contrib import messages
from django.http import FileResponse, Http404
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from socle.droits import journaliser
from socle.langues import plus_tard
from socle.models import Instance, Journal, Utilisateur
from socle.views import droit

from .avis import avertir_responsables
from .models import Autorisation, Candidature, Exterieur, Poste, effacer_document

# Un autre module qui réserve quelque chose au nom d'une personne déclare ici de quoi le retirer (voir `orgues.mineurs`).
RETRAITS = []  # f(acteur, cible, champ) -> nombre d'éléments retirés, responsables prévenus
MODULES = ["orgues.mineurs"]


def retrait(fonction):
    RETRAITS.append(fonction)
    return fonction


TAILLE_MAX = 5 * 1024 * 1024
TYPES = {b"%PDF-": "application/pdf", b"\xff\xd8\xff": "image/jpeg", b"\x89PNG\r\n\x1a\n": "image/png"}
EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}


def type_du_fichier(fichier):
    """Le contenu décide, pas le nom : renvoie le type, ou None."""
    fichier.seek(0)
    debut = fichier.read(8)
    fichier.seek(0)
    return next((t for signature, t in TYPES.items() if debut.startswith(signature)), None)


class AutorisationForm(forms.ModelForm):
    class Meta:
        model = Autorisation
        fields = ["fichier", "responsable", "contact", "signee_le"]
        widgets = {"signee_le": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}
        help_texts = {"fichier": gettext_lazy("PDF, JPEG ou PNG, 5 Mo au plus.")}

    def clean_fichier(self):
        f = self.cleaned_data.get("fichier")
        if not f or f == self.instance.fichier and not f.storage.exists(f.name):  # fichier perdu (restauration partielle)
            raise forms.ValidationError(_("Joignez le document signé."))
        if f.size > TAILLE_MAX:
            raise forms.ValidationError(_("Document trop lourd (5 Mo au plus)."))
        if not f.name.lower().endswith(tuple(EXTENSIONS)) or not type_du_fichier(f):
            raise forms.ValidationError(_("Format refusé : PDF, JPEG ou PNG seulement."))
        return f

    def clean_signee_le(self):
        if self.cleaned_data["signee_le"] > localdate():
            raise forms.ValidationError(_("La date de signature ne peut pas être à venir."))
        return self.cleaned_data["signee_le"]


def fiche(genre, pk):
    modele = Utilisateur if genre == "compte" else Exterieur
    cible = get_object_or_404(modele, pk=pk, mineur=True)
    champ = "personne" if genre == "compte" else "exterieur"
    return cible, champ, Autorisation.objects.filter(**{champ: cible}).first()


@droit("planning.gerer_autorisation_mineur")
def autorisation(request, genre, pk):
    """Dépôt (ou remplacement) du document ; l'état et les actions s'affichent ici, jamais le contenu."""
    cible, champ, existante = fiche(genre, pk)
    # Lu avant la validation : le formulaire affecte déjà le nouveau fichier à l'instance.
    ancien = existante.fichier.name if existante and existante.fichier else None
    form = AutorisationForm(request.POST or None, request.FILES or None, instance=existante)
    if form.is_valid():
        objet = form.save(commit=False)
        setattr(objet, champ, cible)
        objet.retiree_le = None
        objet.save()
        if ancien != objet.fichier.name:
            effacer_document(objet.fichier.storage, ancien)
        journaliser(request.user, gettext_lazy("Autorisation de mineur déposée"), objet, niveau=Journal.Niveau.INFO, module="planning")
        messages.success(request, _("Autorisation enregistrée."))
        return redirect(f"autorisation_{genre}", pk)
    contexte = {"cible": cible, "genre": genre, "autorisation": existante, "form": form, "retirer": reverse(f"autorisation_retirer_{genre}", args=[pk])}
    return render(request, "planning/autorisation.html", contexte)


@droit("planning.voir_autorisation_mineur")
def autorisation_ouvrir(request, pk):
    objet = get_object_or_404(Autorisation, pk=pk)
    if not objet.fichier:
        raise Http404
    try:
        type_ = type_du_fichier(objet.fichier) or "application/octet-stream"
        reponse = FileResponse(
            objet.fichier.open("rb"),
            content_type=type_,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline",
                     "Content-Security-Policy": "sandbox; default-src 'none'"},
        )
    except FileNotFoundError:  # fichier perdu (restauration partielle)
        raise Http404
    journaliser(request.user, gettext_lazy("Autorisation de mineur ouverte"), objet, niveau=Journal.Niveau.WARNING, module="planning")
    return reponse


@require_POST
@droit("planning.gerer_autorisation_mineur")
def autorisation_retirer(request, genre, pk):
    """Plus rien de nouveau ; le document est effacé ; les services déjà prévus sont signalés, ou retirés selon le réglage."""
    cible, champ, objet = fiche(genre, pk)
    if not objet or objet.retiree_le:
        raise Http404
    effacer_document(objet.fichier.storage, objet.fichier.name)
    objet.fichier, objet.retiree_le = "", localdate()
    objet.save()
    journaliser(request.user, gettext_lazy("Autorisation de mineur retirée"), objet, niveau=Journal.Niveau.WARNING, module="planning")
    retires = retirer_ou_alerter(request.user, cible, champ)
    messages.success(request, _("Autorisation retirée : plus aucune planification possible."))
    if retires:
        messages.warning(request, _("%(n)s élément(s) à venir retiré(s) : les responsables sont prévenus.") % {"n": retires})
    return redirect(f"autorisation_{genre}", pk)


def retirer_ou_alerter(acteur, cible, champ):
    """Selon le réglage, retire ce qui est à venir ; sinon (et pour un office en cours) alerte seulement."""
    retirer = Instance.objects.values_list("mineurs_desaffecter", flat=True).get()
    retires = 0
    filtre = {champ: cible, "office__fin__gt": now(), "office__annule": False}
    for poste in Poste.objects.filter(**filtre).select_related("office__type", "fonction"):
        valeurs = {"personne": str(cible), "fonction": poste.fonction}
        texte = gettext_lazy("%(personne)s est mineur et l'autorisation est retirée (%(fonction)s)")
        if retirer and poste.office.debut > now():
            setattr(poste, champ, None)
            poste.confirme = False
            poste.save()
            retires += 1
            texte = gettext_lazy("Autorisation de mineur retirée : %(personne)s n'est plus affecté (%(fonction)s), le poste est vacant")
        avertir_responsables(acteur, poste.office, plus_tard(lambda: texte % valeurs), importante=True)
    if not retirer:
        return 0
    for c in Candidature.objects.filter(**filtre, office__debut__gt=now()).select_related("office__type", "fonction"):
        texte = plus_tard(lambda: _("Autorisation de mineur retirée : candidature de %(personne)s supprimée (%(fonction)s)") % {"personne": cible, "fonction": c.fonction})
        avertir_responsables(acteur, c.office, texte, importante=True)
        c.delete()
        retires += 1
    for module in MODULES:
        import_module(module)
    return retires + sum(f(acteur, cible, champ) for f in RETRAITS)


@droit("planning.gerer_autorisation_mineur")
def autorisation_modele(request):
    return render(request, "planning/autorisation_modele.html")
