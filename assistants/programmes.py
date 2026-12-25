"""Programmes des offices et demandes de publication de partitions. Les références des lectures, jamais leurs textes (AELF)."""

from django.utils.timezone import localdate

from repertoire import views
from repertoire.models import Chant, Ligne, Moment, Partition, Programme, avec_extraits
from repertoire.programme import LIGNES_MAX, Acces, contexte, contexte_lectures, depart, enregistrer, jour_liturgique, partition_commune, temps_du_jour

from .chants import ID, par_nom
from .formulaires import soumettre
from .lecture import extrait
from .offices import office_visible
from .outils import ErreurOutil, objet, outil

COMPOSER = "repertoire.composer_programmes"
PUBLIER = "repertoire.publier_partitions"
LIGNE = objet({
    "moment": {"type": "string", "maxLength": 100, "description": "Nom d'un moment connu. Vide avec « libre », ou pour une ligne sans moment."},
    "libre": {"type": "string", "maxLength": 100, "description": "Nom d'un moment tapé à la main."},
    "chant": {"type": "integer", "minimum": 0, "description": "Identifiant du chant. 0 : aucun."},
    "partition": {"type": "integer", "minimum": 0, "description": "Partition publiée de ce chant. 0 : aucune. Absente : celle par défaut."},
    "partagee": {"type": "boolean", "description": "Vrai : reprend la partition du moment auquel celui-ci est lié."},
    "texte": {"type": "string", "maxLength": 300, "description": "Précision, ou texte seul (« Silence »)."},
    "titre": {"type": "string", "description": "Celui du chant, rendu par voir_programme ; ignoré ici."},
})


@outil(
    "Voir un programme",
    "Programme d'un office : lignes dans l'ordre et « version », à rendre à composer_programme. Pour qui compose, un programme jamais enregistré (version 0) montre les moments du programme type prévus ce jour-là. « lectures » : leurs références seules, vide si elles ne sont pas encore connues.",
    droit="planning.voir_planning", parametres={"office": ID}, requis=["office"],
)
def voir_programme(compte, office):
    acces = Acces(office_visible(compte, office), compte)
    if not (acces.compose or acces.visible):
        raise ErreurOutil("Le programme de cet office n'est pas publié.")
    lignes = depart(acces) if acces.compose else contexte(acces)["lignes"]
    lectures = contexte_lectures(acces)["lectures"]  # rien si l'office a changé depuis qu'elles ont été reprises
    return {
        "office": office, "nom": acces.office.resume(), "version": acces.programme.version if acces.programme else 0,
        "publie": bool(acces.programme and acces.programme.publie), "masque_par_un_pdf": bool(acces.pdf),
        "lectures": lectures.texte if lectures else "",
        "lignes": [
            {
                "moment": str(x.moment or ""), "libre": x.libre, "chant": x.chant_id or 0, "titre": str(x.chant or ""),
                "partition": x.partition_id or 0, "partagee": x.partagee, "texte": x.texte,
            }
            for x in lignes if x.nom_moment or x.chant or x.texte
        ],
    }


@outil(
    "Proposer des chants",
    "Chants qui conviennent à un office, les mieux adaptés d'abord : prévus ce jour-là par un recueil, du temps liturgique, de toute l'année. 30 au plus.",
    droit=COMPOSER,
    parametres={
        "office": ID, "moment": {"type": "string", "description": "Par son nom. Absent : tous."}, "texte": {"type": "string", "description": "Mots cherchés."},
        "tout": {"type": "boolean", "description": "Vrai : aussi les chants d'autres moments."},
    },
    requis=["office"],
)
def proposer_chants(compte, office, moment="", texte="", tout=False):
    office = office_visible(compte, office)
    [pk] = par_nom(Moment, [moment]) if moment else [None]
    trouves = Chant.objects.visibles(compte).filter(archive=False).chercher(texte).avec_usage().proposes(pk, temps_du_jour(office), jour_liturgique(office), tout)
    trouves = trouves[:30]
    if texte and compte.has_perm("repertoire.voir_partitions"):
        trouves = avec_extraits(trouves.prefetch_related("reference_set__recueil"), texte)
    return {
        "chants": [
            {
                "id": c.pk, "titre": c.titre, "messe": c.messe, "signature": c.signature, "du_moment": c.du_moment, "prevu_ce_jour": c.du_jour, "du_temps": c.du_temps == 2,
                "fois_chante": c.fois or 0, "derniere_fois": localdate(c.derniere).isoformat() if c.derniere else None, **extrait(c),
            }
            for c in trouves
        ]
    }


def _ligne(n, moments, moment="", libre="", chant=0, partition=None, partagee=None, texte="", titre=""):
    x = Ligne(moment=moments.get(moment.casefold()), libre="" if moment else libre.strip(), texte=texte.strip())
    if chant and not (trouve := Chant.objects.filter(pk=chant).first()):
        raise ErreurOutil(f"Ligne {n} : chant {chant} introuvable.")
    x.chant = trouve if chant else None
    if partition:
        x.partition = Partition.objects.filter(pk=partition, chant=x.chant, etat=Partition.Etat.PUBLIEE).first() if x.chant else None
        if not x.partition:
            raise ErreurOutil(f"Ligne {n} : la partition {partition} n'est pas une partition publiée de ce chant.")
    elif partition is None and x.chant and not partagee:
        x.partition = partition_commune(x.chant)
    x.partagee = bool(not x.partition and x.moment and x.moment.partage_id and (partagee is None or partagee))
    if not (x.nom_moment or x.chant or x.texte):
        raise ErreurOutil(f"Ligne {n} vide.")
    return x


@outil(
    "Composer un programme",
    "Remplace toutes les lignes du programme d'un office : partir de celles de voir_programme. Déjà publié, l'équipe est prévenue ; sinon il reste en brouillon.",
    droit=COMPOSER, ecrit=True,
    parametres={
        "office": ID, "version": {"type": "integer", "minimum": 0, "description": "Celle de voir_programme : refusé si quelqu'un l'a changé depuis."},
        "lignes": {"type": "array", "maxItems": LIGNES_MAX, "items": LIGNE},
    },
    requis=["office", "version", "lignes"],
)
def composer_programme(compte, office, version, lignes):
    acces = Acces(office_visible(compte, office), compte)
    connus = Moment.objects.in_bulk(par_nom(Moment, [x["moment"] for x in lignes if x.get("moment")]))
    moments = {m.nom.casefold(): m for m in connus.values()}
    composees = [_ligne(n, moments, **x) for n, x in enumerate(lignes, 1)]
    if not enregistrer(acces, compte, composees, str(version), False):
        raise ErreurOutil("Quelqu'un a modifié ce programme entre-temps : relire avec voir_programme.")
    return {"office": office, "version": version + 1, "lignes": len(composees), "masque_par_un_pdf": bool(acces.pdf)}


@outil(
    "Publier un programme", "Montre le programme à l'équipe et la prévient, ou le repasse en brouillon.",
    droit=COMPOSER, ecrit=True, parametres={"office": ID, "publie": {"type": "boolean", "description": "Faux : repasser en brouillon."}}, requis=["office", "publie"],
)
def publier_programme(compte, office, publie):
    soumettre(compte, views.programme_publier if publie else views.programme_depublier, office, {})
    if not Programme.objects.filter(office=office, publie=publie).exists():
        raise ErreurOutil("Rien n'a changé : ce programme n'a jamais été enregistré, ou un PDF envoyé le masque.")
    return {"office": office, "publie": publie}


@outil(
    "Lister les partitions proposées", "Partitions personnelles dont la publication au répertoire est demandée. « fichier » est à rendre à traiter_demande_partition.",
    droit=PUBLIER,
)
def lister_demandes_partition(compte):
    liste = Partition.objects.filter(etat=Partition.Etat.DEMANDEE).select_related("chant", "proprietaire", "reference__recueil")
    return {"demandes": [{"id": p.pk, "chant": p.chant_id, "titre": str(p.chant), "libelle": p.libelle, "pages": p.pages, "de": str(p.proprietaire), "fichier": p.fichier.name} for p in liste]}


@outil(
    "Répondre à une partition proposée", "Publie la partition au répertoire, ou la laisse personnelle. Son propriétaire est prévenu. La faire d'abord relire dans l'application.",
    droit=PUBLIER, ecrit=True, parametres={"id": ID, "fichier": {"type": "string"}, "accepter": {"type": "boolean"}, "motif": {"type": "string", "maxLength": 300}},
    requis=["id", "fichier", "accepter"],
)
def traiter_demande_partition(compte, id, fichier, accepter, motif=""):
    if refus := soumettre(compte, views.partition_traiter, id, {"fichier": fichier, "accepte": accepter, "motif": motif}):
        raise ErreurOutil(" ".join(refus))  # seul avertissement de cette page : la demande a changé
    return {"id": id, "acceptee": accepter}
