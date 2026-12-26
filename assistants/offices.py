"""Offices et affectations. Ni coordonnées, ni texte d'AELF."""

from django.utils.timezone import localtime
from django.utils.translation import gettext_lazy

from planning import lieux, masse, views
from planning.forms import OfficeCreationForm, OfficeForm
from planning.models import Candidature, Fonction, Office, TypeOffice
from repertoire.models import Moment
from socle.models import Journal, Lieu

from .chants import ID, erreurs, par_nom
from .formulaires import actuel, avertissements, requete, soumettre
from .lecture import JOUR
from .outils import ErreurOutil, objet, outil

VOIR = "planning.voir_planning"
AFFECTER = "planning.affecter"
HEURE = {"type": "string", "maxLength": 5, "description": "HH:MM, dans le fuseau de l'instance."}
PERSONNE = {"type": "string", "maxLength": 20, "description": "Clé donnée par proposer_personnes : « u12 » (compte) ou « e3 » (extérieur)."}
OFFICES = {"type": "array", "maxItems": 200, "items": ID, "description": "Identifiants des offices."}
SERIES = {"type": "boolean", "description": "Vrai : avec tous les offices à venir de leurs séries."}
NOMBRE = {"type": "integer", "minimum": 1, "description": "Nombre annoncé par l'aperçu, fait avec les mêmes arguments. S'il a changé, rien n'est fait."}
CHAMPS = {
    "type": ID | {"description": "Type d'office, voir reperes_planning."},
    "date": JOUR,
    "heure": HEURE,
    "duree": {"type": "integer", "description": "En minutes."},
    "lieu": {"type": "integer", "minimum": 0, "description": "Voir reperes_planning. 0 : aucun à la modification, celui du type à la création."},
    "titre": {"type": "string", "description": "Vide : le nom du type."},
    "langues": {"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 5}, "description": "Codes : « FR », « LA »."},
    "note": {"type": "string", "maxLength": 5000, "description": "Visible par toutes les personnes qui voient l'office."},
    "besoins": {
        "type": "array", "maxItems": 50, "description": "Nombre de personnes attendues, pour les seules fonctions à changer.",
        "items": objet({"fonction": ID, "nombre": {"type": "integer", "minimum": 0, "maximum": 50}}, ["fonction", "nombre"]),
    },
}


def office_visible(compte, pk):
    return Office.objects.visibles(compte).select_related("type", "lieu").get(pk=pk)


def _saisie(champs):
    champs = dict(champs)
    besoins = {f"besoin_{b['fonction']}": b["nombre"] for b in champs.pop("besoins", [])}
    if inconnues := besoins.keys() - {f"besoin_{pk}" for pk in Fonction.objects.values_list("pk", flat=True)}:
        raise ErreurOutil(f"Fonction inconnue : {', '.join(sorted(i.removeprefix('besoin_') for i in inconnues))}.")
    if champs.get("lieu") == 0:
        champs["lieu"] = None
    return champs | besoins


@outil("Repères du planning", "Types d'office, lieux et fonctions, avec leurs identifiants. « occupe_aussi » : autres lieux qu'un événement dans ce lieu occupe, à sens unique. « jours » : le nombre ne vaut que ces jours-là, « autres_jours » sinon. À lire avant de créer un office.", droit=VOIR)
def reperes_planning(compte):
    return {
        "types": [
            {"id": t.pk, "nom": t.nom, "duree": t.duree, "lieu": t.lieu_id, "langues": t.langues.split(), "besoins": [{"fonction": b.fonction_id, "nombre": b.nombre} | ({"jours": b.regle, "autres_jours": b.autres_jours} if b.regle else {}) for b in t.besointype_set.all()]}
            for t in TypeOffice.objects.all()
        ],
        "lieux": [{"id": l.pk, "nom": l.nom, "occupe_aussi": [x.pk for x in l.occupe_aussi.all()]} for l in Lieu.objects.prefetch_related("occupe_aussi")],
        "fonctions": [{"id": f.pk, "nom": f.nom} for f in Fonction.objects.all()],
    }


@outil(
    "Voir un office",
    "Un office, son jour liturgique, les célébrations possibles, ses postes et les volontaires en attente. « lieu_deja_pris » : autres offices au même moment dans ce lieu ou un lieu lié, pour qui peut modifier l'office. « personne » vide : poste à pourvoir.",
    droit=VOIR, parametres={"id": ID}, requis=["id"],
)
def voir_office(compte, id):
    o = office_visible(compte, id)
    possibles = views.celebrations_possibles(o)
    nommer = lambda t: {"personne": masse.cle(t) if t else "", "nom": str(t or "")}  # noqa: E731
    return {
        "id": o.pk, "nom": str(o), "titre": o.titre, "type": o.type_id, "debut": localtime(o.debut).isoformat(), "fin": localtime(o.fin).isoformat(),
        "lieu": o.lieu_id, "nom_lieu": str(o.lieu or ""), "lieu_deja_pris": lieux.decrire([o], compte) if compte.has_perm("planning.modifier_office") else "", "langues": o.langues.split(), "note": o.note,
        "publie": o.publie, "annule": o.annule, "motif_annulation": o.motif_annulation, "passe": o.est_passe, "en_serie": bool(o.serie),
        "jour_liturgique": str(possibles.get(o.celebration, possibles[""]).nom), "celebration": o.celebration,
        "celebrations_possibles": [{"cle": cle, "nom": str(j.nom)} for cle, j in possibles.items()],
        "postes": [
            {"id": p.pk, "fonction": p.fonction_id, "nom_fonction": p.fonction.nom, "confirme": p.confirme} | nommer(p.titulaire)
            for p in o.poste_set.select_related("fonction", "personne", "exterieur")
        ],
        "volontaires": [
            {"id": c.pk, "fonction": c.fonction_id} | nommer(c.titulaire) for c in Candidature.objects.filter(office=o).select_related("personne", "exterieur")
        ],
    }


@outil(
    "Créer un office",
    "Crée un office, ou une série, en brouillon. Ce qui manque reprend le type d'office : durée, lieu, titre, langues, besoins et programme (selon le jour liturgique). Une série de messes saute le Vendredi et le Samedi saints.",
    droit="planning.creer_office", ecrit=True,
    parametres=CHAMPS | {
        "moments": {"type": "array", "maxItems": 100, "items": {"type": "string"}, "description": "Moments du programme, par leur nom, dans l'ordre."},
        "anticipee": {"type": "boolean", "description": "Vrai : la veille au soir, célébrer la messe du lendemain."},
        "repetition": {"type": "string", "enum": [cle for cle, _t in OfficeCreationForm.base_fields["repetition"].choices if cle], "description": "Exige jusqu_au ou occurrences."},
        "jusqu_au": JOUR,
        "occurrences": {"type": "integer", "maximum": 366},
        "intervalle": {"type": "integer", "maximum": 99, "description": "Répétition personnalisée : tous les N…"},
        "unite": {"type": "string", "enum": [cle for cle, _t in OfficeCreationForm.base_fields["unite"].choices if cle]},
        "jours_semaine": {"type": "array", "maxItems": 7, "items": {"type": "integer", "minimum": 0, "maximum": 6}, "description": "0 : lundi."},
        "mensuel": {"type": "string", "enum": [cle for cle, _t in OfficeCreationForm.base_fields["mensuel"].choices]},
    },
    requis=["type", "date", "heure"],
)
def creer_office(compte, moments=(), **champs):
    if champs.get("repetition") and not champs.get("jusqu_au") and not champs.get("occurrences"):
        raise ErreurOutil("Une série se borne : préciser jusqu_au ou occurrences.")
    request = requete(compte, _saisie(champs) | {"moments": par_nom(Moment, moments)})
    form = OfficeCreationForm(request.POST)
    if not form.is_valid() or not views.enregistrer_sans_conflit(request, form):
        raise erreurs(form)
    niveau = Journal.Niveau.WARNING if any(o.est_passe for o in form.offices) else Journal.Niveau.DEBUG
    views.journaliser_offices(compte, gettext_lazy("Création : office"), form.offices, niveau)
    return {"offices": [{"id": o.pk, "nom": str(o), "debut": localtime(o.debut).isoformat()} for o in form.offices], "avertissements": avertissements(request)}


@outil(
    "Modifier un office",
    "Change les seuls champs donnés. Les personnes concernées sont prévenues. Baisser un besoin peut retirer quelqu'un : l'avertissement le nomme.",
    droit="planning.modifier_office", ecrit=True,
    parametres={"id": ID} | CHAMPS | {
        "celebration": {"type": "string", "maxLength": 20, "description": "Clé prise dans « celebrations_possibles » de voir_office."},
        "suivants": {"type": "boolean", "description": "Vrai : reporter ces changements, sauf la célébration, sur les suivants de la série."},
    },
    requis=["id"],
)
def modifier_office(compte, id, celebration=None, suivants=False, **champs):
    office, textes = office_visible(compte, id), []
    if champs:
        textes = soumettre(compte, views.office_modifier, id, actuel(OfficeForm(instance=office)) | _saisie(champs) | {"suivants": suivants})
    if celebration is not None:
        possibles = views.celebrations_possibles(office_visible(compte, id))  # après un éventuel changement de date
        if celebration not in possibles:
            raise ErreurOutil(f"Célébration impossible ce jour-là. Clés possibles : {', '.join(f'« {cle} »' for cle in possibles)}.")
        soumettre(compte, views.office_celebration, id, {"celebration": celebration})
    return {"id": id, "avertissements": textes}


@outil(
    "Annuler ou rétablir un office", "L'office annulé reste au planning, barré. Les personnes concernées sont prévenues.",
    droit="planning.annuler_office", ecrit=True,
    parametres={"id": ID, "annule": {"type": "boolean", "description": "Faux : rétablir."}, "motif": {"type": "string"}}, requis=["id", "annule"],
)
def annuler_office(compte, id, annule, motif=""):
    soumettre(compte, views.office_annuler, id, {"annule": annule, "motif": motif})
    return {"id": id, "annule": annule}


@outil(
    "Publier des offices", "Publie des brouillons : l'équipe les voit et chaque personne prévue est prévenue. Ne se défait pas.",
    droit="planning.publier_planning", ecrit=True, parametres={"offices": OFFICES}, requis=["offices"],
)
def publier_offices(compte, offices):
    return {"publies": views.publier_offices(compte, Office.objects.visibles(compte).filter(pk__in=offices, publie=False))}


@outil(
    "Affecter un poste", "Donne un poste d'un office à une personne, ou le libère si « personne » est vide. Les personnes concernées sont prévenues.",
    droit=AFFECTER, ecrit=True, parametres={"poste": ID | {"description": "Voir voir_office."}, "personne": PERSONNE}, requis=["poste", "personne"],
)
def affecter_poste(compte, poste, personne):
    return {"poste": poste, "personne": personne, "avertissements": soumettre(compte, views.poste_affecter, poste, {"titulaire": personne})}


@outil(
    "Répondre à un volontaire", "Accepter lui donne le poste et le prévient ; refuser retire sa proposition, sans le prévenir.",
    droit=AFFECTER, ecrit=True, parametres={"id": ID | {"description": "Voir « volontaires » de voir_office."}, "accepter": {"type": "boolean"}}, requis=["id", "accepter"],
)
def repondre_volontaire(compte, id, accepter):
    soumettre(compte, views.candidature_traiter, id, {"reponse": "oui" if accepter else "non"})
    return {"id": id, "accepte": accepter}


# Actions en masse : l'aperçu ne change rien, l'action exige le nombre qu'il a annoncé.


def _choisis(compte, offices, series):
    choisis = masse.selectionner(compte, offices, series)
    if not choisis:
        raise ErreurOutil("Aucun de ces offices n'est visible avec ce compte.")
    return choisis


def _titulaire(fonction, personne):
    fonction = Fonction.objects.get(pk=fonction)
    if not (titulaire := masse.competents(fonction).get(personne)):
        raise ErreurOutil(f"« {personne} » ne peut pas tenir cette fonction : voir proposer_personnes.")
    return fonction, titulaire


def _verifier(annonce, reel):
    if annonce != reel:
        raise ErreurOutil(f"Rien n'a été fait : {reel} possible(s) et non {annonce}. Refaire l'aperçu.")


def _lignes(lignes):
    return [{"office": l.office.pk, "nom": l.office.resume(), "possible": l.possible, "motif": str(l.motif), "alertes": [str(a) for a in l.alertes]} for l in lignes]


@outil(
    "Proposer des personnes",
    "Personnes qui tiennent une fonction, des plus disponibles aux moins disponibles pour ces offices, avec le nombre d'offices qu'elles tiennent déjà autour.",
    droit=AFFECTER, parametres={"offices": OFFICES, "fonction": ID, "series": SERIES}, requis=["offices", "fonction"],
)
def proposer_personnes(compte, offices, fonction, series=False):
    trouvees = masse.candidats(_choisis(compte, offices, series), Fonction.objects.get(pk=fonction))
    return {"personnes": [{"personne": c["cle"], "nom": str(c["titulaire"]), "disponible": c["dispo"], "sur": c["total"], "deja_prevue": c["charge"]} for c in trouvees]}


AFFECTATION = {"offices": OFFICES, "fonction": ID, "personne": PERSONNE, "series": SERIES}


@outil(
    "Aperçu d'une affectation", "Ce que ferait affecter_offices : pour chaque office, si c'est possible, sinon pourquoi, et les alertes. Ne change rien.",
    droit=AFFECTER, parametres=AFFECTATION, requis=["offices", "fonction", "personne"],
)
def apercu_affectation(compte, offices, fonction, personne, series=False):
    fonction, titulaire = _titulaire(fonction, personne)
    lignes = masse.plan_affectation(_choisis(compte, offices, series), fonction, titulaire)
    masse.avertir_charge(lignes, titulaire)
    return {"nom": str(titulaire), "nombre": sum(l.possible for l in lignes), "offices": _lignes(lignes)}


@outil(
    "Affecter une personne à plusieurs offices", "Donne un poste libre de cette fonction partout où c'est possible, en prévenant une seule fois. Faire d'abord apercu_affectation.",
    droit=AFFECTER, ecrit=True, parametres=AFFECTATION | {"nombre": NOMBRE}, requis=["offices", "fonction", "personne", "nombre"],
)
def affecter_offices(compte, offices, fonction, personne, nombre, series=False):
    fonction, titulaire = _titulaire(fonction, personne)
    lignes = masse.affecter_en_masse(compte, _choisis(compte, offices, series), fonction, titulaire)
    _verifier(nombre, sum(l.possible for l in lignes))  # l'erreur annule tout
    return {"affectes": nombre, "offices": _lignes(lignes)}


SUPPRESSION = "planning.supprimer_office"


@outil(
    "Aperçu d'une suppression", "Offices que supprimerait supprimer_offices, et ceux qui restent parce qu'ils sont passés. Ne change rien.",
    droit=SUPPRESSION, parametres={"offices": OFFICES, "series": SERIES}, requis=["offices"],
)
def apercu_suppression(compte, offices, series=False):
    choisis = _choisis(compte, offices, series)
    possibles = masse.supprimables(choisis)
    return {
        "nombre": len(possibles), "a_supprimer": [{"id": o.pk, "nom": o.resume(), "publie": o.publie} for o in possibles],
        "gardes_car_passes": [{"id": o.pk, "nom": o.resume()} for o in choisis if o not in possibles],
        "personnes_concernees": len({personne for personne, _o in views.concernes(possibles)}),
    }


@outil(
    "Supprimer des offices", "Supprime définitivement un ou plusieurs offices à venir, avec équipe et programme. Faire d'abord apercu_suppression.",
    droit=SUPPRESSION, ecrit=True, parametres={"offices": OFFICES, "series": SERIES, "nombre": NOMBRE}, requis=["offices", "nombre"],
)
def supprimer_offices(compte, offices, nombre, series=False):
    n = masse.supprimer_en_masse(compte, _choisis(compte, offices, series))
    _verifier(nombre, n)  # l'erreur annule tout
    return {"supprimes": n}
