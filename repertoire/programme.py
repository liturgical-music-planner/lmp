"""Programme d'un office : qui peut le voir et le composer, formulaire, enregistrement.

On y accède connecté, ou par le lien d'un extérieur : les adresses existent en double, la seconde avec le jeton.
"""

from dataclasses import dataclass
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.views import redirect_to_login
from django.db.models import Q
from django.http import Http404
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.timezone import localdate, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from planning.acces import trouver
from planning.aelf import references_deduites
from planning.avis import avertir
from planning.liturgie import ANTICIPEE, calendrier, choix, genres, jour_celebre, nature, saison
from planning.models import Exterieur, Office, Poste
from planning.noms import simple
from socle.droits import journaliser
from socle.langues import plus_tard
from socle.models import Journal, Notification, Utilisateur

from .models import Chant, Lectures, Ligne, LigneType, Moment, Partition, Programme, ProgrammePdf, ProgrammeType, Temps, relier

LIGNES_MAX = 150  # six champs par ligne ; Django refuse plus de 1000 champs par envoi
LIBRE = "custom"  # moment « Personnalisé » : son nom se tape à la main
PARTAGE = "shared"  # partition reprise d'un autre moment


@dataclass
class Acces:
    """Une personne, compte ou extérieur, devant un office qu'elle a le droit de voir."""

    office: Office
    titulaire: Utilisateur | Exterieur
    jeton: str = ""
    jours: dict | None = None  # calendrier déjà calculé, quand plusieurs offices s'impriment ensemble

    def __post_init__(self):
        champ = "exterieur" if isinstance(self.titulaire, Exterieur) else "personne"
        postes = Poste.objects.filter(office=self.office, **{champ: self.titulaire}).select_related("fonction")
        self.fonctions = [p.fonction for p in postes]
        self.compose = any(f.compose for f in self.fonctions) or (
            champ == "personne" and self.titulaire.has_perm("repertoire.composer_programmes")
        )
        self.programme = Programme.objects.filter(office=self.office).first()
        self.pdf = ProgrammePdf.objects.filter(office=self.office).first()  # masque `programme`

    @property
    def diffuse(self):
        """L'équipe voit déjà un programme."""
        return bool(self.pdf or self.programme and self.programme.publie)

    @property
    def visible(self):
        return self.diffuse or bool(self.programme and self.compose)

    @property
    def pret(self):
        """Un PDF envoyé, ou un programme publié avec au moins un chant : il ne manque au plus que la publication de l'office."""
        return bool(self.pdf or self.programme and self.programme.publie and self.programme.ligne_set.exclude(chant=None).exists())

    @property
    def exportable(self):
        """Rien ne s'exporte d'un office non publié, d'un brouillon ou d'un programme sans chant."""
        return self.office.publie and self.pret

    @property
    def telechargeable(self):
        """Les partitions : à qui est attendu, à qui compose, à qui voit tout le répertoire."""
        voit = not self.jeton and self.titulaire.has_perm("repertoire.voir_partitions")
        return self.visible and bool(self.fonctions or self.compose or voit)

    def adresse(self, nom):
        return reverse(f"{nom}_lien", args=[self.jeton, self.office.pk]) if self.jeton else reverse(nom, args=[self.office.pk])

    @property
    def adresses(self):
        return {nom: self.adresse(f"programme_{nom}") for nom in ("composer", "ligne", "chercher", "publier", "depublier", "pdf", "fichier", "retirer", "lectures")}

    @property
    def retour(self):
        if self.jeton:
            return f"{reverse('acces', args=[self.jeton])}#program-{self.office.pk}"
        return reverse("office", args=[self.office.pk])


def avec_acces(vue):
    """Trouve l'office demandé ; 404 si la personne, connectée ou venue par un lien, n'y a pas accès."""

    @login_not_required
    @wraps(vue)
    def controlee(request, pk, jeton=""):
        if jeton:
            lien = trouver(jeton)
            if not lien or not lien.exterieur:
                raise Http404
            offices = Office.objects.filter(
                publie=True, fin__gte=now(), pk__in=Poste.objects.filter(exterieur=lien.exterieur).values("office")
            )
            titulaire = lien.exterieur
        elif request.user.is_authenticated:
            offices, titulaire = Office.objects.visibles(request.user), request.user
        else:
            return redirect_to_login(request.get_full_path())
        office = offices.select_related("type", "lieu").filter(pk=pk).first()
        if not office:
            raise Http404
        return vue(request, Acces(office, titulaire, jeton))

    return controlee


def section(request, office, exterieur, jeton):
    """Programme affiché sur la page d'un office (voir `planning.complements`)."""
    acces = Acces(office, exterieur or request.user, jeton)
    if not acces.compose and not acces.visible:
        # Un extérieur n'a que cette page : lui dire que le programme viendra, sans rien en montrer.
        if jeton:
            return render_to_string("repertoire/_non_publie.html", {"office": office})
        donnees = contexte_lectures(acces)
        return render_to_string("repertoire/_lectures.html", donnees, request) if donnees["montrer_lectures"] else ""
    # Un seul lecteur de PDF par page, même quand elle montre plusieurs offices.
    poser, request.lecteur_pose = not getattr(request, "lecteur_pose", False), True
    donnees = contexte(acces) | contexte_lectures(acces) | {"poser_lecteur": poser}
    return render_to_string("repertoire/_programme.html", donnees, request)


def cle_aelf(office):
    """Ce dont dépendent les références reprises d'AELF : si l'office change, elles sont à reprendre."""
    return f"{office.type.office_aelf} {office.debut.timestamp():.0f} {office.celebration}"


def contexte_lectures(acces):
    lectures = Lectures.objects.filter(office=acces.office).first()
    if lectures and lectures.aelf not in ("", cle_aelf(acces.office)):
        lectures = None
    aelf = bool(acces.office.type.office_aelf and not acces.jeton)  # les textes : jamais sans connexion
    a_preciser = aelf and not lectures
    if lectures and not lectures.aelf and not (acces.compose or acces.visible):
        lectures = None  # tapées à la main : diffusées avec le programme
    utiles = lectures or ProgrammeType.objects.filter(type=acces.office.type, lectures=True).exists()
    return {
        "acces": acces,
        "office": acces.office,
        "lectures": lectures,
        "aelf": aelf,
        "a_preciser": a_preciser,
        "a_remplir": a_preciser and not settings.DEMO,
        "montrer_lectures": bool(aelf or utiles and (acces.compose or lectures and lectures.texte)),
    }


def remplir_lectures(acces):
    """Reprend les références d'AELF, jamais par-dessus une saisie, même faite pendant l'appel. Hors du journal : personne ne les a tapées."""
    cle, siennes = cle_aelf(acces.office), Lectures.objects.filter(office=acces.office)
    ancienne = siennes.first()
    if ancienne and ancienne.aelf in ("", cle):
        return
    if not (texte := references_deduites(acces.office)[:1500]):
        return
    if ancienne:
        siennes.filter(aelf=ancienne.aelf).update(texte=texte, aelf=cle)
    else:
        Lectures.objects.bulk_create([Lectures(office=acces.office, texte=texte, aelf=cle)], ignore_conflicts=True)


def contexte(acces):
    lignes = []
    if acces.programme and not acces.pdf:
        lignes = acces.programme.ligne_set.select_related("moment", "chant", "partition__reference__recueil")
        lignes = [x for x in relier(list(lignes)) if acces.compose or x.chant or x.texte or x.source]
        ouverts = set()
        if not acces.jeton:
            ouverts = set(Chant.objects.visibles(acces.titulaire).filter(ligne__in=lignes).values_list("pk", flat=True))
        for avant, x in zip([None, *lignes], lignes):
            x.lien = x.chant_id in ouverts
            x.suite = bool(avant and x.nom_moment and avant.nom_moment == x.nom_moment)  # le moment n'est pas répété
    vide = not any(x.chant_id or x.texte or x.source for x in lignes)
    return {"acces": acces, "office": acces.office, "programme": acces.programme, "lignes": lignes, "vide": vide}


# Composition : une ligne en cours de saisie est une `Ligne` sans identifiant.


def depart(acces, copier=None):
    """Lignes à afficher : celles du programme copié, du programme enregistré, ou du programme type."""
    source = copier or acces.programme
    if source:
        lignes = source.ligne_set.select_related("moment", "chant", "partition__reference__recueil")
        return list(lignes.prefetch_related("chant__reference_set__recueil"))  # sans partition, le titre montre la référence du chant
    modele = ProgrammeType.objects.filter(type=acces.office.type).first()
    if not modele:
        return [Ligne()]
    [genre] = genres([acces.office])
    return [Ligne(moment=m, partagee=bool(m.partage_id)) for m in modele.moments_du_jour(genre)]


def adaptables(type_office, personne):
    """[(programme, ses nouvelles lignes, moments retirés, moments ajoutés)] : les programmes à venir, encore vides, qui ne suivent pas les règles du type.

    Vide : des moments et rien d'autre. Un chant, un texte, un moment tapé à la main, un PDF ou une publication l'écartent."""
    trame = list(LigneType.objects.filter(programme__type=type_office).select_related("moment"))
    regles = {x.moment_id: x for x in trame if x.regle}
    if not regles or not personne.has_perm("repertoire.composer_programmes"):
        return []
    contenu = Ligne.objects.exclude(chant=None, partition=None, texte="", libre="")
    programmes = Programme.objects.filter(
        office__in=Office.objects.visibles(personne), office__type=type_office, office__annule=False, office__fin__gte=now(),
        office__programmepdf=None, publie=False,
    ).exclude(pk__in=contenu.values("programme"))
    programmes = list(programmes.select_related("office__type").prefetch_related("ligne_set__moment").order_by("office__debut", "office"))
    rangs, trouves = {x.moment_id: n for n, x in enumerate(trame)}, []
    for p, genre in zip(programmes, genres([p.office for p in programmes])):
        anciennes = list(p.ligne_set.all())
        if not anciennes:  # vidé exprès
            continue
        voulus = {pk for pk, x in regles.items() if x.prevu(*genre)}
        gardees = [x for x in anciennes if x.moment_id not in regles or x.moment_id in voulus]
        retires = [x.moment for x in anciennes if x not in gardees]
        lignes = [Ligne(moment=x.moment, partagee=x.partagee) for x in gardees]
        ajoutes = [x.moment for x in trame if x.moment_id in voulus - {ligne.moment_id for ligne in anciennes}]
        for m in ajoutes:  # après le dernier moment qui le précède dans le programme type
            place = max((n for n, x in enumerate(lignes, 1) if rangs.get(x.moment_id, len(trame)) < rangs[m.pk]), default=0)
            lignes.insert(place, Ligne(moment=m, partagee=bool(m.partage_id)))
        if retires or ajoutes:
            trouves.append((p, lignes, retires, ajoutes))
    return trouves


def adapter(type_office, personne, choisis):
    """Adapte les programmes choisis (numéros d'offices, en texte). `enregistrer` écarte celui que quelqu'un vient de changer."""
    return sum(
        enregistrer(Acces(p.office, personne), personne, lignes, str(p.version), False)
        for p, lignes, _retires, _ajoutes in adaptables(type_office, personne) if str(p.office_id) in choisis
    )


def partition_commune(chant):
    """Partition choisie par défaut : la première qui n'est réservée à aucune fonction."""
    return chant.partition_set.filter(etat=Partition.Etat.PUBLIEE, fonctions=None).first()


def lues(donnees):
    """Lignes envoyées par le formulaire, dans l'ordre. Un identifiant inconnu compte comme vide."""
    colonnes = [donnees.getlist(nom) for nom in ("moment", "song", "score", "text", "custom")]
    n = len(colonnes[0])
    if n > LIGNES_MAX or any(len(c) != n for c in colonnes):
        raise ValueError
    moments, chants, partitions = (
        {str(o.pk): o for o in modele.filter(pk__in=[v for v in valeurs if v.isdecimal() and len(v) < 10])}
        for modele, valeurs in zip(
            (Moment.objects, Chant.objects, Partition.objects.filter(etat=Partition.Etat.PUBLIEE)), colonnes
        )
    )
    lignes = []
    for moment, chant, partition, texte, libre in zip(*colonnes):
        x = Ligne(moment=moments.get(moment), chant=chants.get(chant), texte=texte.replace("\0", "").strip()[:300])  # caractère nul : refusé par la base
        x.libre = libre.replace("\0", "").strip()[:100] if moment == LIBRE else ""
        x.partagee = bool(partition == PARTAGE and x.moment and x.moment.partage_id)
        partition = partitions.get(partition)
        x.partition = partition if partition and x.chant and partition.chant_id == x.chant.pk else None
        if x.nom_moment or x.chant or x.texte:
            lignes.append(x)
    return lignes


def valeurs(lignes):
    return [(x.moment_id, x.libre, x.chant_id, x.partition_id, x.partagee, x.texte) for x in lignes]


def ecrire(lignes):
    return ", ".join(f"{x.nom_moment} {x.chant or x.texte}".strip() for x in lignes) or "–"


def enregistrer(acces, acteur, lignes, version, publier):
    """Remplace tout le programme. Renvoie False, sans rien écrire, si quelqu'un l'a changé entre-temps."""
    programme, _nouveau = Programme.objects.select_for_update().get_or_create(office=acces.office)
    if str(programme.version) != version:
        return False
    anciennes = list(programme.ligne_set.select_related("moment", "chant"))
    change = valeurs(lignes) != valeurs(anciennes)
    if change:
        niveau = Journal.Niveau.WARNING if programme.est_passe else Journal.Niveau.DEBUG
        detail = _("Avant : %(avant)s. Après : %(apres)s.") % {"avant": ecrire(anciennes), "apres": ecrire(lignes)}
        journaliser(acces.titulaire, gettext_lazy("Modification : programme"), plus_tard(acces.office.resume), detail, niveau, "repertoire")
        programme.ligne_set.all().delete()
        for n, x in enumerate(lignes):
            x.programme, x.ordre = programme, n
        Ligne.objects.bulk_create(lignes)
    deja = programme.publie
    programme.publie = deja or publier
    programme.version += 1
    programme.save()
    if programme.publie and not deja:
        journaliser(acces.titulaire, gettext_lazy("Publication : programme"), plus_tard(acces.office.resume), module="repertoire")
    if programme.publie and (change or not deja) and not acces.pdf:
        prevenir(acteur, acces.office, gettext_lazy("Programme des chants modifié : %s") if deja else gettext_lazy("Programme des chants publié : %s"))
    return True


def prevenir(acteur, office, texte):
    postes = office.poste_set.exclude(personne=None).select_related("personne")
    avertir(acteur, {(p.personne, office) for p in postes}, texte, genre=Notification.Genre.REPERTOIRE)


def copiables(acces):
    """Programmes récents d'offices que la personne voit : même type d'abord."""
    if acces.jeton:
        offices = Office.objects.filter(publie=True, pk__in=Poste.objects.filter(exterieur=acces.titulaire).values("office"))
    else:
        offices = Office.objects.visibles(acces.titulaire)
    programmes = Programme.objects.filter(office__in=offices).exclude(office=acces.office)
    if acces.jeton or not acces.titulaire.has_perm("repertoire.composer_programmes"):
        programmes = programmes.filter(publie=True, office__programmepdf=None)
    programmes = programmes.select_related("office__type").order_by("-office__debut")
    meme = list(programmes.filter(office__type=acces.office.type)[:20])
    return meme + list(programmes.exclude(office__type=acces.office.type)[:10])


def voisins(acces):
    """[(titre, programme ou None, ses lignes)] : juste avant et juste après, les programmes avec un chant que la personne peut voir.

    Même type d'office et même genre de jour : dimanches et fêtes entre eux, semaine avec semaine. Le jour compté est celui
    célébré (le samedi soir anticipé vaut le dimanche), et ce même jour n'est ni avant ni après."""
    office, personne = acces.office, acces.titulaire
    programmes = Programme.objects.filter(
        office__in=Office.objects.visibles(personne), office__type=office.type, office__annule=False, office__programmepdf=None, ligne__chant__isnull=False
    )
    if not personne.has_perm("repertoire.composer_programmes"):
        siens = Poste.objects.filter(personne=personne, fonction__compose=True).values("office")
        programmes = programmes.filter(Q(publie=True) | Q(office__in=siens))
    programmes = programmes.select_related("office__type").distinct()
    avant = programmes.filter(Q(office__debut__lt=office.debut) | Q(office__debut=office.debut, office__lt=office.pk))
    apres = programmes.filter(Q(office__debut__gt=office.debut) | Q(office__debut=office.debut, office__gt=office.pk))

    def premier(suite):
        # shortcut: 120 programmes regardés, à augmenter si une solennité n'en retrouve pas une autre malgré des messes chaque jour
        suite = list(suite[:120])
        offices = [office, *(p.office for p in suite)]
        dates = [localdate(o.debut) for o in offices]
        tous = calendrier(min(dates), max(dates) + timedelta(days=1))
        ici, *jours = [jour_celebre(d, o.celebration, tous) for d, o in zip(dates, offices)]
        fetes = nature(ici) != "semaine"
        return next((p for p, j in zip(suite, jours) if j.date != ici.date and (nature(j) != "semaine") == fetes), None)

    trouves = [(_("Avant"), premier(avant.order_by("-office__debut", "-office"))), (_("Après"), premier(apres.order_by("office__debut", "office")))]
    return [(titre, p, p.ligne_set.exclude(chant=None).select_related("moment", "chant") if p else []) for titre, p in trouves]


def messes_entieres():
    """Noms des messes dont des chants ont un moment, sans répéter celles qui ne diffèrent que par la casse ou les accents."""
    noms = Chant.objects.filter(archive=False, moments__isnull=False).exclude(messe="").values_list("messe", flat=True)
    return [nom for _cle, nom in sorted({simple(nom): nom for nom in noms.order_by("-messe")}.items())]


def poser_messe(lignes, messe, remplacer=False):
    """Pose les chants d'une messe, un par moment, sur les lignes à compléter. Renvoie les moments (posés, laissés car déjà remplis, sans ligne)."""
    chants = {}
    for chant in Chant.objects.filter(archive=False, messe__unaccent__iexact=messe).prefetch_related("moments"):
        for moment in chant.moments.all():
            chants.setdefault(moment, chant)
    poses, laisses = [], []
    for x in lignes:
        if x.moment not in chants or x.moment in poses + laisses:
            continue
        chant = chants[x.moment]
        if (x.chant or x.texte) and x.chant != chant and not remplacer:
            laisses.append(x.moment)
            continue
        poses.append(x.moment)
        if x.chant != chant:
            x.chant, x.texte, x.partition = chant, "", partition_commune(chant)
            x.partagee = bool(x.moment.partage_id and not x.partition)
    return poses, laisses, [m for m in sorted(chants, key=lambda m: m.ordre) if m not in poses + laisses]


def jour_liturgique(office):
    """Jour célébré à cet office ; pour une messe anticipée, celui du lendemain."""
    jour = localdate(office.debut)
    demain = jour + timedelta(days=1)
    jours = calendrier(jour, demain)
    if office.celebration == ANTICIPEE:
        return jours[demain]
    return choix(jours[jour], jours[demain]).get(office.celebration, jours[jour])


def saison_du_jour(office):
    """Une messe anticipée suit le temps du lendemain."""
    return saison(localdate(office.debut) + timedelta(days=office.celebration == ANTICIPEE))


def temps_du_jour(office):
    return Temps.objects.filter(saison=saison_du_jour(office))
