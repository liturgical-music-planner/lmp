from datetime import timedelta

from django import template
from django.templatetags.static import static
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from markdown_it import MarkdownIt

from socle.confirmations import a_confirmer
from socle.models import Notification

register = template.Library()

# `html` éteint : le HTML saisi est échappé ; les liens javascript:, vbscript:, file: et data: sont refusés par la bibliothèque.
# `breaks` : un retour à la ligne reste un retour à la ligne, comme dans les textes déjà saisis. Pas d'images distantes.
MARKDOWN = MarkdownIt("commonmark", {"html": False, "breaks": True}).disable("image")


def _lien_externe(rendu, jetons, i, options, env):
    if jetons[i].attrGet("href").lower().startswith(("http:", "https:", "//")):
        jetons[i].attrSet("target", "_blank")
        jetons[i].attrSet("rel", "noopener noreferrer")
    return rendu.renderToken(jetons, i, options, env)


MARKDOWN.add_render_rule("link_open", _lien_externe)

# Paroles : gras et italique seulement. « 1. », « - » ou « # » restent tels qu'imprimés ; ni lien, ni image, ni HTML.
PAROLES = MarkdownIt("zero", {"breaks": True}).enable(["emphasis", "newline", "escape"])


@register.filter
def markdown(texte):
    return mark_safe(MARKDOWN.render(texte or ""))


@register.filter
def paroles(texte):
    return mark_safe(PAROLES.render(texte or ""))


@register.simple_tag
def avec_icone(icone, texte):
    """Contenu d'un bouton : le texte, que `serrer` (`socle.js`) remplace par l'icône là où la place manque."""
    return format_html('<svg class="icone" aria-hidden="true"><use href="{}#{}"/></svg><span>{}</span>', static("socle/icones.svg"), icone, texte)


@register.simple_tag
def lien_externe(url, texte):
    """Lien vers un autre site, ouvert dans un nouvel onglet et suivi de la flèche."""
    return format_html(
        '<a href="{}" target="_blank" rel="noopener noreferrer">{} <svg class="sortant" aria-hidden="true"><use href="{}#sortant"/></svg><span class="cache">{}</span></a>',
        url, texte, static("socle/icones.svg"), _("(nouvel onglet)"),
    )


@register.simple_tag(takes_context=True)
def confirmer(context, action, texte):
    """Attribut d'un formulaire : `socle.js` demande alors confirmation avant de l'envoyer."""
    return format_html('data-confirmer="{}"', texte) if a_confirmer(context["instance"], action) else ""


@register.inclusion_tag("socle/_recap.html", takes_context=True)
def recap_semaine(context):
    """Carte d'accueil : le dernier récapitulatif hebdomadaire reçu, tant qu'il date de moins de sept jours."""
    depuis = now() - timedelta(days=7)
    return {"recap": context["request"].user.notification_set.filter(genre=Notification.Genre.RECAP, date__gte=depuis).first()}


@register.simple_tag(takes_context=True)
def confirmation_requise(context, action):
    return a_confirmer(context["instance"], action)


@register.inclusion_tag("socle/_supprimer.html", takes_context=True)
def bouton_supprimer(context, url, action="supprimer", texte="", demander=False, cible="", icone="corbeille"):
    """`demander` : la page de confirmation propose un choix, elle s'affiche donc toujours.

    `cible` : seule partie de la page à remplacer après coup, quand la confirmation est demandée.
    """
    return {
        "url": url,
        "cible": cible,
        "icone": icone,
        "texte": texte or _("Supprimer"),
        "demander": demander or a_confirmer(context["instance"], action),
        "csrf_token": context["csrf_token"],
    }


@register.inclusion_tag("socle/_periode.html", takes_context=True)
def periode(context, vue, debut, fin, precedent, suivant):
    """Sélecteur de période (« jour », « mois », « semaine » ou « annee ») : voisins, période affichée grisée, retour au jour. Garde les filtres de l'adresse."""
    def nom(jour):
        if vue == "annee":
            return str(jour.year)
        if vue == "jour":
            return date_format(jour, "j M")
        if vue == "mois":
            return date_format(jour, "F").capitalize()
        return _("Sem. %s") % date_format(jour + timedelta(days=3), "W")  # le mercredi ou le jeudi : bon numéro quelle que soit la semaine

    if vue == "semaine":
        precedent, suivant = debut - timedelta(days=7), debut + timedelta(days=7)
    ici = debut <= localdate() <= fin
    cette = {"jour": _("Aujourd'hui"), "mois": _("Aujourd'hui"), "semaine": _("Cette semaine"), "annee": _("Cette année")}[vue]
    base = context["request"].GET.copy()
    base.pop("date", None)
    base = base.urlencode()
    return {
        "ici": ici,
        "avant": (nom(precedent), f"?{base}&date={precedent:%Y-%m-%d}"),
        "milieu": (cette if ici else nom(debut), f"?{base}&date={debut:%Y-%m-%d}"),
        "apres": (nom(suivant), f"?{base}&date={suivant:%Y-%m-%d}"),
        "retour": f"?{base}",
    }
