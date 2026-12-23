"""Durées de conservation des données personnelles et effacement automatique.

Un module déclare ses durées avec `regle` et ses effacements avec `effacement` (voir `orgues.effacement`) :
le panneau « Données personnelles » des réglages et la commande `erase_data` les prennent tous.
"""

from datetime import timedelta
from importlib import import_module

from django.utils.timezone import now
from django.utils.translation import gettext as _

REGLES = {}  # clé -> (libellé complet, durée par défaut en mois, titre court)
EFFACEMENTS = []  # (libellé, clé de durée, sélection(limite) -> queryset, application(queryset) -> nombre, description(objet))
MODULES = ["orgues.effacement", "planning.effacement", "socle.effacement"]  # modules qui déclarent leurs règles
APERCU_MAX = 20


def regle(cle, libelle, defaut, titre=""):
    """`titre` : pour les réglages ; à défaut, le début du libellé, jusqu'aux deux-points."""
    REGLES[cle] = (libelle, defaut, titre)


def effacement(libelle, cle, selection, application, description=str):
    EFFACEMENTS.append((libelle, cle, selection, application, description))


def charger():
    for module in MODULES:
        import_module(module)


def mois(instance, cle):
    return instance.durees_donnees.get(cle, REGLES[cle][1])


def a_traiter(instance, cle, selection):
    """Ce qu'une règle effacerait maintenant ; 0 mois : jamais rien."""
    n = mois(instance, cle)
    liste = selection(now() - timedelta(days=30 * n))  # Limite : un mois = 30 jours
    return liste if n else liste.none()


def apercu(instance):
    """[(libellé, nombre, premières descriptions, activée, jamais)] de ce que la prochaine passe effacerait."""
    charger()
    lignes = []
    for libelle, cle, selection, _application, description in EFFACEMENTS:
        liste = a_traiter(instance, cle, selection)
        lignes.append((libelle, liste.count(), [description(o) for o in liste[:APERCU_MAX]], validee(instance, cle), not mois(instance, cle)))
    return lignes


def validee(instance, cle):
    """Une règle n'agit que si elle existait à la validation ; sans liste enregistrée (ancienne validation), aucune."""
    return bool(instance.apercu_valide_le) and cle in instance.apercu_regles


def valider(instance):
    charger()
    Instance = type(instance)
    Instance.objects.update(apercu_valide_le=now(), apercu_regles=[cle for _l, cle, *_ in EFFACEMENTS])


def a_valider(instance):
    return any(not v for _l, _n, _d, v, _j in apercu(instance))


def a_effacer(instance):
    return sum(n for _l, n, _d, _v, _j in apercu(instance))


def effacer(instance):
    """Applique tout, sauf tant que l'administrateur n'a pas validé l'aperçu. Renvoie {libellé: nombre}, ou None."""
    if not instance.apercu_valide_le:
        return None
    charger()
    faits = {}
    for libelle, cle, selection, application, _description in EFFACEMENTS:
        if not validee(instance, cle):
            continue
        faits[libelle] = application(a_traiter(instance, cle, selection))
    return faits


def alerte(instance):
    """Texte à montrer à qui gère, ou ''."""
    if not instance.alertes_donnees or not (n := a_effacer(instance)):
        return ""
    if instance.apercu_valide_le and not a_valider(instance):
        return _("%(n)s élément(s) de données personnelles seront effacés à la prochaine passe automatique.") % {"n": n}
    return _("%(n)s élément(s) de données personnelles dépassent leur durée de conservation : rien ne s'efface tant que l'effacement n'est pas activé.") % {"n": n}


PAGES = {"mentions": "mentions_texte", "donnees": "donnees_texte", "cookies": "cookies_texte"}


def durees(instance):
    """[(libellé, durée)] tirés des réglages : ce que les pages d'information annoncent."""
    from .models import Journal

    charger()
    jamais = _("pas d'effacement automatique")
    lignes = [(libelle, _("%s mois") % n if (n := mois(instance, cle)) else jamais) for cle, (libelle, *_reste) in REGLES.items()]
    for niveau in Journal.Niveau:
        jours = getattr(instance, f"journal_{niveau.name.lower()}")
        lignes.append((_("Journal de l'application, niveau %s") % niveau.label, _("%s jours") % jours if jours else jamais))
    return lignes


def ajouter_accord(form):
    """Case d'accord obligatoire sur un formulaire public, sauf si l'organisation gère l'accord ailleurs (réglage)."""
    from django import forms
    from django.urls import reverse
    from django.utils.html import format_html

    from .models import Instance

    instance = Instance.objects.get()
    if not instance.accord_public:
        return
    aide = format_html(
        _('Voir <a href="{}" target="_blank">comment vos données sont utilisées</a>.{}'),
        reverse("page_donnees"),
        format_html(_(" Contact : {}."), instance.dpo_contact) if instance.dpo_contact else "",
    )
    form.fields["accord"] = forms.BooleanField(label=_("J'accepte que mes données soient utilisées pour traiter ma demande"), help_text=aide)


class AccordMiddleware:
    """Un compte qui n'a pas donné son accord (ou l'a retiré) le donne avant tout le reste, si l'instance le demande."""

    PERMISES = {"accord", "page_mentions", "page_donnees", "page_cookies", "deconnexion", "logo", "icone"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.shortcuts import redirect
        from django.urls import Resolver404, resolve, reverse
        from django.utils.http import quote

        from .models import Instance

        compte = request.user
        if compte.is_authenticated and not compte.accord_donnees_le and Instance.objects.values_list("accord_comptes", flat=True).get():
            try:
                page = resolve(request.path_info).url_name or ""
            except Resolver404:
                page = ""
            if page not in self.PERMISES:
                return redirect(f"{reverse('accord')}?next={quote(request.get_full_path())}")
        return self.get_response(request)
