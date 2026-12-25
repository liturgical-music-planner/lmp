"""Premiers outils, en lecture seule. Ni coordonnées, ni texte d'AELF."""

from datetime import date, timedelta

from django.core.paginator import Paginator
from django.db.models.functions import Lower
from django.utils.timezone import localtime

from planning.models import Office
from repertoire.models import Chant, Partition, avec_extraits
from socle.models import Instance

from .outils import ErreurOutil, outil

PERIODE_MAX = 92  # jours
JOUR = {"type": "string", "maxLength": 10, "description": "AAAA-MM-JJ"}


@outil("Mon compte", "Nom et droits du compte au nom duquel l'assistant agit, et si l'écriture est autorisée sur cette instance.", droit=None)
def mon_compte(compte):
    instance = Instance.objects.get()
    return {
        "nom": str(compte), "administrateur": compte.is_superuser, "droits": sorted(compte.get_all_permissions()),
        "organisation": instance.nom, "ecriture_autorisee": instance.mcp_ecriture,
    }


def extrait(chant):
    """Après `avec_extraits`."""
    return {"extrait": chant.extrait} if hasattr(chant, "extrait") else {}


@outil(
    "Chercher un chant",
    "Cherche dans le répertoire par titre, auteur, compositeur, cote, paroles ou référence de recueil (« ABC 123 »). `extrait` : le passage des paroles qui a répondu. Sans texte : tout le répertoire. 50 chants par page.",
    droit="repertoire.voir_partitions",
    parametres={
        "texte": {"type": "string", "maxLength": 200, "description": "Mots cherchés, accents et majuscules sans importance."},
        "page": {"type": "integer", "minimum": 1, "description": "1 si absent."},
    },
)
def chercher_chants(compte, texte="", page=1):
    liste = Chant.objects.visibles(compte).filter(archive=False).chercher(texte).order_by(Lower("titre"), "pk")
    pages = Paginator(liste.prefetch_related("reference_set__recueil"), 50)
    chants = avec_extraits(pages.page(page).object_list if page <= pages.num_pages else [], texte)
    return {
        "total": pages.count, "page": page, "pages": pages.num_pages,
        "chants": [{"id": c.pk, "titre": c.titre, "messe": c.messe, "signature": c.signature, "references": [str(r) for r in c.reference_set.all()], **extrait(c)} for c in chants],
    }


@outil(
    "Voir un chant",
    "Fiche complète d'un chant : crédits, langues, moments, temps liturgiques, paroles, références dans les recueils et partitions visibles.",
    droit="repertoire.voir_partitions",
    parametres={"id": {"type": "integer", "minimum": 1, "description": "Identifiant donné par chercher_chants."}},
    requis=["id"],
)
def voir_chant(compte, id):
    c = Chant.objects.visibles(compte).get(pk=id)
    return {
        "id": c.pk, "titre": c.titre, "messe": c.messe, "credits": {str(role): nom for role, nom in c.credits}, "cote": c.cote, "langues": c.langue, "note": c.note, "archive": c.archive,
        "moments": [str(m) for m in c.moments.all()], "temps": [str(t) for t in c.temps.all()],
        "paroles": c.paroles, "paroles_a_verifier": c.paroles_relevees,
        "references": [{"recueil": r.recueil.nom, "sigle": r.recueil.sigle, "numero": r.numero} for r in c.reference_set.select_related("recueil")],
        "partitions": [{"id": p.pk, "libelle": p.libelle, "pages": p.pages} for p in Partition.objects.visibles(compte).filter(chant=c)],
    }


def periode(debut, fin):
    try:
        debut, fin = date.fromisoformat(debut), date.fromisoformat(fin)
    except ValueError:
        raise ErreurOutil("Date attendue sous la forme AAAA-MM-JJ.") from None
    if not timedelta() <= fin - debut < timedelta(days=PERIODE_MAX):
        raise ErreurOutil(f"La fin doit suivre le début, {PERIODE_MAX} jours au plus.")
    return debut, fin


@outil(
    "Lister les offices",
    f"Offices visibles par le compte entre deux dates comprises ({PERIODE_MAX} jours au plus). Heures dans le fuseau de l'instance.",
    droit="planning.voir_planning",
    parametres={"debut": JOUR, "fin": JOUR}, requis=["debut", "fin"],
)
def lister_offices(compte, debut, fin):
    debut, fin = periode(debut, fin)
    offices = Office.objects.visibles(compte).filter(debut__date__gte=debut, debut__date__lte=fin).select_related("type", "lieu")
    return {
        "offices": [
            {
                "id": o.pk, "nom": str(o), "type": o.type.nom, "debut": localtime(o.debut).isoformat(), "fin": localtime(o.fin).isoformat(),
                "lieu": str(o.lieu or ""), "publie": o.publie, "annule": o.annule, "note": o.note,
            }
            for o in offices
        ]
    }
