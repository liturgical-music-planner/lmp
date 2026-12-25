"""Annuaire en lecture : les contacts des autres modules, sans copie. Chaque type n'apparaît que pour qui a déjà le droit d'en voir les coordonnées."""

from unicodedata import combining, normalize

from django.apps import apps
from django.urls import reverse
from django.utils.translation import gettext as _

from .models import Utilisateur, trier


def sans(texte):
    return "".join(c for c in normalize("NFD", texte.casefold()) if not combining(c)).strip()


def rechercher(q, fiche):
    texte = sans(" ".join([fiche["nom"], *fiche["emails"], *fiche["telephones"]]))
    return all(mot in texte for mot in sans(q).split())


class Fiche:
    """Une personne vue d'un module : `nom` pour le tri (`trier`), `prenom` vide car le nom est déjà complet."""

    prenom = ""

    def __init__(self, type_, nom, email="", tel="", url=""):
        self.type, self.nom, self.email, self.tel, self.url = type_, nom.strip(), email.strip(), tel.strip(), url
        self.pk = 0


def _recueillir(user):
    """[(clé du type, libellé, [Fiche])] selon les droits de `user`."""
    Exterieur, Facteur, Reservation, Signalement = (
        apps.get_model(m) for m in ("planning.Exterieur", "orgues.Facteur", "orgues.Reservation", "orgues.Signalement")
    )
    from orgues.models import EFFACE  # ce module dépend de celui-ci

    gerer_orgues = user.has_perm("orgues.gerer_orgues")
    sources = []
    if user.has_perm("socle.voir_utilisateurs"):
        sources.append(("utilisateur", _("Utilisateur"), [
            Fiche("utilisateur", str(u), u.email, u.telephone, reverse("utilisateur_voir", args=[u.pk]))
            for u in Utilisateur.objects.filter(is_active=True)
        ]))
    if user.has_perm("planning.gerer_exterieurs"):
        sources.append(("exterieur", _("Extérieur"), [
            Fiche("exterieur", e.nom, e.email, e.telephone, reverse("exterieur_modifier", args=[e.pk])) for e in Exterieur.presents()
        ]))
    if gerer_orgues:
        sources.append(("facteur", _("Facteur"), [Fiche("facteur", f.nom, tel=f.contact, url=reverse("facteur_modifier", args=[f.pk])) for f in Facteur.objects.all()]))
        sources.append(("signalement", _("Signalement"), [
            Fiche("signalement", s.nom, url=reverse("signalement_suivre", args=[s.pk])) for s in Signalement.objects.exclude(nom="")
        ]))
    if user.has_perm("orgues.voir_reservants"):
        # Utilisateurs et extérieurs sont déjà listés ; ne restent que les demandeurs saisis à la main.
        demandeurs = {}
        ouvrir = gerer_orgues and user.has_perm("orgues.voir_orgues")  # droits de la page d'une réservation, qui ignore les refusées
        for r in Reservation.objects.filter(personne=None, exterieur=None).exclude(groupe__in=["", EFFACE]).order_by("-pk"):
            cle = sans(r.email) if r.email and gerer_orgues else sans(r.groupe)
            fiche = demandeurs.setdefault(cle, Fiche("demandeur", r.groupe, r.email if gerer_orgues else "", r.contact if gerer_orgues else ""))
            if ouvrir and not fiche.url and not r.refusee:
                fiche.url = reverse("reservation", args=[r.pk])
        sources.append(("demandeur", _("Demandeur d'orgue"), list(demandeurs.values())))
    return sources


def fiches(user):
    """(lignes, [(clé, libellé)]) : une ligne par personne probable, avec ses types."""
    sources = _recueillir(user)
    libelles = {cle: libelle for cle, libelle, _liste in sources}
    groupes, par_email, par_nom = [], {}, {}
    for fiche in trier(f for _c, _l, liste in sources for f in liste):
        g = par_email.get(sans(fiche.email)) if fiche.email else None
        if g is None:
            g = par_nom.get(sans(fiche.nom))
            if g is not None and fiche.type in {f.type for f in g}:
                g = None  # deux homonymes du même type : on ne les confond pas
        if g is None:
            g = []
            groupes.append(g)
        g.append(fiche)
        if fiche.email:
            par_email.setdefault(sans(fiche.email), g)
        par_nom.setdefault(sans(fiche.nom), g)
    lignes, ordre = [], list(libelles)
    for g in groupes:
        liens = [(libelles[f.type], f.url) for f in sorted(g, key=lambda f: ordre.index(f.type))]
        lignes.append({
            "nom": g[0].nom,
            "emails": list(dict.fromkeys(f.email for f in g if f.email)),
            "telephones": list(dict.fromkeys(f.tel for f in g if f.tel)),
            "types": [f.type for f in g],
            "liens": liens,
            "url": next((url for _l, url in liens if url), ""),  # la ligne entière ouvre la première fiche
            "doublon": len({f.type for f in g}) > 1,
        })
    return lignes, [(c, l) for c, l, _x in sources]
