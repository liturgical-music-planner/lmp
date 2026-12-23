"""Actions sur une sélection d'offices, sans requête web : affecter une personne, supprimer. Droits contrôlés ici."""

from dataclasses import dataclass, field
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from socle.models import Instance, Utilisateur, trier

from .avis import avertir
from .charge import controler
from .models import Candidature, Exterieur, Office, Poste
from .views import conflits, supprimer_offices, verrou


@dataclass
class Ligne:
    office: Office
    motif: str = ""  # pourquoi rien ne sera fait ; vide : affectation possible
    deja: bool = False
    sans_place: bool = False
    poste: Poste | None = None
    alertes: list = field(default_factory=list)

    @property
    def possible(self):
        return not self.motif


def exiger(acteur, droit):
    if not acteur.has_perm(droit):
        raise PermissionDenied


def selectionner(acteur, pks, series=False):
    """Les offices choisis que l'acteur voit ; `series` : avec tout ce qui reste à venir de leurs séries."""
    visibles = Office.objects.visibles(acteur)
    choisis = visibles.filter(pk__in=[pk for pk in map(str, pks) if pk.isdecimal()])
    if series:
        choisis = choisis | visibles.filter(serie__in=choisis.exclude(serie=None).values("serie"), fin__gt=now())
    return list(choisis.select_related("type", "lieu").order_by("debut", "pk"))


def cle(titulaire):
    return f"{'e' if isinstance(titulaire, Exterieur) else 'u'}{titulaire.pk}"


def competents(fonction):
    """{clé: personne} de ceux qui peuvent tenir cette fonction, comme à l'affectation d'un seul poste."""
    personnes = trier(fonction.competents(Utilisateur).filter(is_active=True))
    return {cle(t): t for t in [*personnes, *trier(fonction.competents(Exterieur))]}


def ligne(office, fonction, titulaire, bloquants, alertes, double):
    l = Ligne(office, alertes=list(alertes.get(titulaire, [])))
    postes = list(office.poste_set.select_related("personne", "exterieur"))
    siens = [p for p in postes if p.titulaire == titulaire]
    l.poste = next((p for p in postes if p.fonction_id == fonction.pk and not p.titulaire), None)
    if any(p.fonction_id == fonction.pk for p in siens):
        l.deja, l.motif = True, _("déjà prévu")
    elif office.annule:
        l.sans_place, l.motif = True, _("office annulé")
    elif not l.poste:
        l.sans_place, l.motif = True, _("aucun poste libre pour cette fonction")
    elif siens and not double:
        l.motif = _("tient déjà un autre poste à cet office")
    elif titulaire in bloquants:
        l.motif = ", ".join(bloquants[titulaire])
    return l


def plan_affectation(offices, fonction, titulaire, indisponibilites=None):
    """Une ligne par office, sans rien enregistrer. `indisponibilites` : {office.pk: conflits(office)} déjà calculés."""
    instance = Instance.objects.get()
    ferme = isinstance(titulaire, Exterieur) or instance.mode_affectation == Instance.Mode.OFFICE  # confirmé d'emblée
    lignes, retenus = [], []
    for office in offices:
        bloquants, alertes = indisponibilites[office.pk] if indisponibilites else conflits(office)
        l = ligne(office, fonction, titulaire, bloquants, alertes, instance.double_poste)
        if l.possible and any(o.debut < office.fin and o.fin > office.debut for o in retenus):
            if ferme:
                l.motif = _("chevauche un autre office de la sélection")
            else:
                l.alertes.append(_("chevauche un autre office de la sélection"))
        if l.possible:
            retenus.append(office)
        lignes.append(l)
    return lignes


def services_de(titulaire, offices):
    """{pk: office} de ce que la personne tient déjà autour de la période choisie."""
    if not offices:
        return {}
    champ = "exterieur" if isinstance(titulaire, Exterieur) else "personne"
    periode = (offices[0].debut - timedelta(days=8), offices[-1].debut + timedelta(days=8))
    postes = Poste.objects.filter(**{champ: titulaire}, office__annule=False, office__debut__range=periode)
    return {p.office_id: p.office for p in postes.select_related("office")}


def avertir_charge(lignes, titulaire):
    """Ajoute aux lignes les règles de charge dépassées, la sélection comptée tout entière."""
    instance = Instance.objects.get()
    services = services_de(titulaire, [l.office for l in lignes])
    services |= {l.office.pk: l.office for l in lignes if l.possible}
    limites = titulaire.limites(instance)
    for l in lignes:
        if l.possible:
            l.alertes += controler(l.office, services.values(), limites, instance)


def candidats(offices, fonction):
    """Personnes de la fonction, les plus disponibles puis les moins chargées d'abord."""
    indisponibilites = {o.pk: conflits(o) for o in offices}
    resultat = []
    for c, titulaire in competents(fonction).items():
        lignes = plan_affectation(offices, fonction, titulaire, indisponibilites)
        utiles = [l for l in lignes if l.deja or not l.sans_place]
        resultat.append(
            {
                "cle": c,
                "titulaire": titulaire,
                "dispo": sum(l.possible or l.deja for l in utiles),
                "total": len(utiles),
                "charge": len(services_de(titulaire, offices)),
            }
        )
    return sorted(resultat, key=lambda x: (-x["dispo"], x["charge"]))  # tri stable : puis l'ordre alphabétique


def affecter_en_masse(acteur, offices, fonction, titulaire):
    """Affecte partout où c'est possible, en un seul message. Renvoie les lignes, faites ou non."""
    exiger(acteur, "planning.affecter")
    if cle(titulaire) not in competents(fonction):
        raise PermissionDenied
    with transaction.atomic():
        verrou()
        visibles = selectionner(acteur, [o.pk for o in offices])
        lignes = []
        for office in visibles:  # un par un : les conflits tiennent compte de ce qui vient d'être enregistré
            [l] = plan_affectation([office], fonction, titulaire)
            if l.possible:
                l.poste.affecter(titulaire)
            lignes.append(l)
        avertir(
            acteur,
            [(l.poste.personne, l.office) for l in lignes if l.possible],
            gettext_lazy("Votre présence est prévue : %s"),
            gettext_lazy("Votre présence est prévue à %d offices."),
        )
    return lignes


def supprimables(offices):
    return [o for o in offices if not o.est_passe]  # ce qui est passé ne se supprime plus


def supprimer_en_masse(acteur, offices):
    """Renvoie le nombre d'offices supprimés."""
    exiger(acteur, "planning.supprimer_office")
    with transaction.atomic():
        verrou()
        choisis = supprimables(selectionner(acteur, [o.pk for o in offices]))
        supprimer_offices(acteur, choisis)
    return len(choisis)
