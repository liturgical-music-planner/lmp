"""Outils d'écriture des chants. Ils passent par le formulaire de la fiche : mêmes contrôles que dans les pages."""

from django.db.models import ProtectedError

from repertoire.forms import ChantForm
from repertoire.models import Chant, Moment, Temps

from .formulaires import actuel
from .outils import ErreurOutil, outil

GERER = "repertoire.gerer_repertoire"
NOMS = {"type": "array", "maxItems": 50, "items": {"type": "string"}}
BREF = {
    "titre": {"type": "string"},
    "messe": {"type": "string", "maxLength": 200, "description": "Messe d'un chant du commun (Kyrie, Gloria…), pour distinguer les homonymes."},
    "auteur": {"type": "string", "description": "Auteur du texte (du refrain seul, si auteur_couplets est donné)."},
    "compositeur": {"type": "string"},
    "arrangeur": {"type": "string"},
    "harmonisateur": {"type": "string"},
    **{f"{role}_couplets": {"type": "string", "description": "Seulement s'il diffère de celui du refrain."} for role in Chant.ROLES},
    "cote": {"type": "string", "maxLength": 50},
    "langues": NOMS | {"description": "Noms en français : « Français », « Latin »."},
    "moments": NOMS | {"description": "Moments de l'office, par leur nom ; un nom inconnu fait répondre la liste des noms possibles."},
    "temps": NOMS | {"description": "Temps liturgiques, de même. Vide : le chant convient toute l'année."},
}
FICHE = BREF | {"paroles": {"type": "string", "maxLength": 20000}, "note": {"type": "string", "maxLength": 5000}}
NOUVEAU = {"type": "boolean", "description": "Vrai : créer même si un chant au titre proche existe déjà."}
ID = {"type": "integer", "minimum": 1}


def erreurs(form):
    return ErreurOutil(" ".join(f"{champ} : {' '.join(textes)}" if champ != "__all__" else " ".join(textes) for champ, textes in form.errors.items()))


def par_nom(modele, noms):
    connus = {o.nom.casefold(): o for o in modele.objects.all()}
    if inconnus := [n for n in noms if n.casefold() not in connus]:
        raise ErreurOutil(f"{modele._meta.verbose_name} : inconnu, {', '.join(inconnus)}. Noms possibles : {', '.join(o.nom for o in connus.values())}.")
    return [connus[n.casefold()].pk for n in noms]


def remplir(chant, champs):
    """Formulaire valide de la fiche, où seuls ces champs changent."""
    champs = dict(champs)
    if "langues" in champs:
        champs["langue"] = champs.pop("langues")
    for nom, modele in (("moments", Moment), ("temps", Temps)):
        if nom in champs:
            champs[nom] = par_nom(modele, champs[nom])
    donnees = actuel(ChantForm(instance=chant)) | champs
    donnees["couplets"] = [role for role in Chant.ROLES if donnees[f"{role}_couplets"]]  # la case que cocherait la personne
    form = ChantForm(donnees, instance=chant)
    if not form.is_valid():
        raise erreurs(form)
    return form


def creer(champs, nouveau, du_lot=None):
    """`du_lot` : {identifiant: ligne} des chants créés dans le même appel, encore inconnus de l'assistant."""
    form, du_lot = remplir(Chant(), champs), du_lot or {}
    if not nouveau and (proches := form.ressemblants()):
        noms = ", ".join(f"{f'ligne {du_lot[c.pk]} de ce lot' if c.pk in du_lot else c.pk} « {c} »{f' ({c.signature})' if c.signature else ''}" for c in proches)
        raise ErreurOutil(f"« {form.cleaned_data['titre']} » ressemble à : {noms}. Reprendre l'un d'eux par son identifiant, ou confirmer avec « nouveau ».")
    return form.save()


@outil(
    "Créer un chant",
    "Ajoute un chant au répertoire. Refusé si un titre proche existe, sauf avec « nouveau ». Pour les chants d'un recueil, préférer completer_sommaire.",
    droit=GERER, ecrit=True, parametres=FICHE | {"nouveau": NOUVEAU}, requis=["titre"],
)
def creer_chant(compte, nouveau=False, **champs):
    chant = creer(champs, nouveau)
    return {"id": chant.pk, "titre": str(chant)}


@outil(
    "Modifier un chant",
    "Change les seuls champs donnés d'un chant ; un texte ou une liste vide efface. « archive » : il n'est plus proposé, les programmes le gardent.",
    droit=GERER, ecrit=True, parametres={"id": ID} | FICHE | {"archive": {"type": "boolean"}}, requis=["id"],
)
def modifier_chant(compte, id, archive=None, **champs):
    chant = Chant.objects.get(pk=id)
    if archive is not None:
        chant.archive = archive
    remplir(chant, champs).save()
    return {"id": chant.pk, "titre": str(chant), "archive": chant.archive}


@outil(
    "Supprimer un chant",
    "Supprime définitivement un chant, ses partitions et ses références. Refusé s'il figure dans un programme : l'archiver alors avec modifier_chant.",
    droit=GERER, ecrit=True, parametres={"id": ID}, requis=["id"],
)
def supprimer_chant(compte, id):
    chant = Chant.objects.get(pk=id)
    if chant.partition_set.exclude(proprietaire=None).exclude(proprietaire=compte).exists():
        raise ErreurOutil("D'autres personnes ont déposé leur partition de ce chant : l'archiver plutôt.")
    try:
        chant.delete()
    except ProtectedError:
        raise ErreurOutil(f"« {chant} » est encore utilisé : suppression impossible, l'archiver plutôt.") from None
    return {"supprime": id}
