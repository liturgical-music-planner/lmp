"""Export du répertoire en zip, pour l'ajouter à une autre instance.

Le zip contient `export.json` (UTF-8) et les PDF sous `files/`. Aucune clé primaire de l'instance ni donnée de compte : les
objets ont un identifiant propre au zip (« m1 », « t1 », « r1 », « c1 »), qui sert aux renvois.

    {"format": "lmp-repertoire", "version": 1, "application": "0.2",
     "moments":  [{"id", "nom", "etiquettes": [nom], "reprend": id de moment ou null}],  # dans l'ordre d'affichage
     "temps":    [{"id", "nom", "saison"}],                                             # saison : `Temps.Saison` ou ""
     "recueils": [{"id", "nom", "sigle", "categorie", "pages", "fichier": "files/….pdf" ou null,
                   "annexe_de": id de recueil ou null, "couverture": "files/….jpg" ou null}],
     "chants":   [{"id", "titre", "messe", les `Chant.CREDITS`, "cote", "langue", "paroles", "paroles_relevees", "note", "archive",
                   "moments": [id], "temps": [id],
                   "references": [{"recueil": id, "nature", "numero", "premiere", "derniere"}],  # pages : entiers ou null
                   "partitions": [{"libelle", "note", "pages", "fonctions": [nom], "fichier": "files/….pdf" ou null,
                                   "reference": rang dans "references" ou null, "defaut": booléen}]}]}

Seules les partitions publiées sont exportées. Celle d'un recueil a `reference` et pas de `fichier` : ses pages sont celles de la
référence, dans le PDF du recueil (joint en entier, seulement s'il sert à un chant exporté). Le recueil dont un autre est l'annexe
vient aussi, comme les images de couverture envoyées.
"""

import json
import zipfile

from django.conf import settings

from .models import Chant, Moment, Partition, Temps

FORMAT, VERSION = "lmp-repertoire", 1
# Ce que l'import accepte (voir `importation`) : un export qui le dépasse serait inutilisable.
NOMBRE_MAX = 10_000  # fichiers du zip, et chants
TAILLE_MAX = 2 * 1024**3 - 1  # du zip, et de tout son contenu ; au-delà, le format change (ZIP64)
MANIFESTE_MAX = 30 * 1024**2


class TropGros(Exception):
    pass


def ecrire(sortie, chants):
    """Écrit le zip de ces chants dans `sortie`. `FileNotFoundError` si un fichier manque sur le disque, `TropGros` au-delà des limites de l'import."""
    chants = list(chants.prefetch_related("moments", "temps", "reference_set__recueil__annexe_de", "partition_set__fonctions"))
    if len(chants) > NOMBRE_MAX:
        raise TropGros
    moments = {m.pk: m for c in chants for m in c.moments.all()}
    tous = {m.pk: m for m in Moment.objects.prefetch_related("etiquettes")}
    a_voir = list(moments)
    while a_voir:  # « reprend la partition de » : le moment visé vient aussi
        if (vise := tous[a_voir.pop()].partage_id) and vise not in moments:
            moments[vise] = tous[vise]
            a_voir.append(vise)
    moments = {pk: f"m{n}" for n, pk in enumerate((pk for pk in tous if pk in moments), 1)}
    temps = list(Temps.objects.filter(pk__in=Chant.temps.through.objects.filter(chant__in=chants).values("temps")))
    ids_temps = {t.pk: f"t{n}" for n, t in enumerate(temps, 1)}
    recueils = {}

    with zipfile.ZipFile(sortie, "w") as archive:  # sans compression : les PDF le sont déjà
        nombre = taille = 0

        def joindre(fichier, extension="pdf"):
            nonlocal nombre, taille
            if not fichier:
                return None
            nombre += 1
            taille += fichier.size
            if nombre >= NOMBRE_MAX or taille > TAILLE_MAX:  # export.json compte aussi ; arrêt avant d'écrire
                raise TropGros
            nom = f"files/{nombre}.{extension}"
            archive.write(fichier.path, nom)
            return nom

        def recueil(r):
            if r.pk not in recueils:
                maitre = recueil(r.annexe_de)["id"] if r.annexe_de else None
                recueils[r.pk] = {"id": f"r{len(recueils) + 1}", "nom": r.nom, "sigle": r.sigle, "categorie": r.categorie, "pages": 0, "fichier": None, "annexe_de": maitre, "couverture": joindre(r.image, "jpg")}
            return recueils[r.pk]

        fiches = []
        for n, c in enumerate(chants, 1):
            references = list(c.reference_set.all())
            rangs = {r.pk: i for i, r in enumerate(references)}
            for r in references:
                fiche = recueil(r.recueil)
                if r.premiere and not fiche["fichier"]:
                    fiche["pages"], fiche["fichier"] = r.recueil.pages, joindre(r.recueil.fichier)
            fiches.append({
                "id": f"c{n}",
                **{champ: getattr(c, champ) for champ in ("titre", "messe", *Chant.CREDITS, "cote", "langue", "paroles", "paroles_relevees", "note", "archive")},
                "moments": [moments[m.pk] for m in c.moments.all()],
                "temps": [ids_temps[t.pk] for t in c.temps.all()],
                "references": [
                    {"recueil": recueil(r.recueil)["id"], "nature": r.nature, "numero": r.numero, "premiere": r.premiere, "derniere": r.derniere}
                    for r in references
                ],
                "partitions": [
                    {
                        "libelle": p.libelle,
                        "note": p.note,
                        "pages": p.pages,
                        "fonctions": [f.nom for f in p.fonctions.all()],
                        "fichier": joindre(p.fichier),
                        "reference": rangs.get(p.reference_id),
                        "defaut": p.par_defaut,
                    }
                    for p in c.partition_set.all()
                    if p.etat == Partition.Etat.PUBLIEE
                ],
            })
        manifeste = {
            "format": FORMAT,
            "version": VERSION,
            "application": settings.VERSION,
            "moments": [
                {"id": i, "nom": tous[pk].nom, "etiquettes": [e.nom for e in tous[pk].etiquettes.all()], "reprend": moments.get(tous[pk].partage_id)}
                for pk, i in moments.items()
            ],
            "temps": [{"id": ids_temps[t.pk], "nom": t.nom, "saison": t.saison} for t in temps],
            "recueils": list(recueils.values()),
            "chants": fiches,
        }
        texte = json.dumps(manifeste, ensure_ascii=False, indent=1).encode()
        if len(texte) > MANIFESTE_MAX or taille + len(texte) > TAILLE_MAX:
            raise TropGros
        archive.writestr("export.json", texte, zipfile.ZIP_DEFLATED)
    if sortie.tell() > TAILLE_MAX:
        raise TropGros
