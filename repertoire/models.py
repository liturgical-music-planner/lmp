import re
import unicodedata
from datetime import timedelta
from functools import reduce
from operator import or_

from django.contrib.postgres.lookups import Unaccent
from django.contrib.postgres.search import TrigramSimilarity
from django.core.exceptions import ValidationError
from django.db import connections, models, transaction
from django.db.models.functions import Concat, Lower
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop as N
from django.utils.translation import ngettext

from planning.liturgie import noms_du_jour
from planning.models import Fonction, Office, Poste, SelonLeJour, TypeOffice
from planning.noms import SANCTORAL, noms_liturgiques, separer_annee, simple
from socle.langues import MOMENT, traductions
from socle.models import Instance, Ordonnee, Utilisateur

from .langues import afficher
from .paroles import FILE, ocr_possible, relever
from .pdf import pages as pages_de
from .pdf import vignette


class Etiquette(models.Model):
    """Rassemble des moments (messe, procession…) pour les grouper à l'écran."""

    nom = models.CharField(_("nom"), max_length=50, unique=True)

    class Meta:
        verbose_name = _("étiquette")
        ordering = ["nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom


class Moment(Ordonnee):
    """Moment d'un office : entrée, psaume, offertoire…"""

    nom = models.CharField(_("nom"), max_length=100, unique=True)
    etiquettes = models.ManyToManyField(Etiquette, blank=True, verbose_name=_("étiquettes"))
    partage = models.ForeignKey(
        "self",
        models.SET_NULL,
        null=True,
        blank=True,
        verbose_name=_("reprend la partition de"),
        help_text=_("Quand une même page sert aux deux moments, par exemple le psaume et l'acclamation. Proposé dans les programmes, modifiable à chaque ligne ; le PDF n'imprime la page qu'une fois."),
    )

    class Meta:
        verbose_name = _("moment")
        ordering = ["ordre", "nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom

    @classmethod
    def par_etiquette(cls):
        """[(étiquette ou None, [moments])] : chaque moment sous sa première étiquette (par nom), l'ordre des moments gardé."""
        groupes = {}
        for m in cls.objects.prefetch_related("etiquettes"):
            e = min(m.etiquettes.all(), key=lambda e: simple(e.nom), default=None)
            groupes.setdefault(e, []).append(m)
        return sorted(groupes.items(), key=lambda g: (g[0] is None, simple(g[0].nom) if g[0] else ""))


class Temps(Ordonnee):
    """Temps liturgique auquel convient un chant."""

    class Saison(models.TextChoices):
        """Temps calculé par `planning.liturgie.saison`."""

        AVENT = "avent", _("Avent")
        NOEL = "noel", _("Temps de Noël")
        CAREME = "careme", _("Carême")
        SAINTE = "sainte", _("Semaine sainte")
        PAQUES = "paques", _("Temps pascal")
        ORDINAIRE = "ordinaire", _("Temps ordinaire")

    nom = models.CharField(_("nom"), max_length=100, unique=True)
    saison = models.CharField(
        _("correspond dans le calendrier à"),
        max_length=10,
        choices=Saison.choices,
        blank=True,
        help_text=_("Les chants de ce temps sont alors proposés en premier à ces dates. Vide : jamais d'office."),
    )

    class Meta:
        verbose_name = _("temps")
        ordering = ["ordre", "nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom


class ChantQuerySet(models.QuerySet):
    def visibles(self, utilisateur):
        """Tout le répertoire, ou seulement les chants des programmes publiés où la personne est attendue."""
        if utilisateur.has_perm("repertoire.voir_partitions"):
            return self
        return self.filter(pk__in=Ligne.objects.destinees(utilisateur).values("chant"))

    def avec_usage(self):
        """Nombre d'offices passés où le chant figurait dans un programme publié, non masqué par un PDF, et date du dernier."""
        lignes = Ligne.objects.filter(
            chant=models.OuterRef("pk"),
            programme__publie=True,
            programme__office__publie=True,
            programme__office__annule=False,
            programme__office__programmepdf=None,
            programme__office__fin__lt=timezone.now(),
        )
        lignes = lignes.order_by().values("chant")
        return self.annotate(
            fois=models.Subquery(lignes.annotate(n=models.Count("programme", distinct=True)).values("n")),
            derniere=models.Subquery(lignes.annotate(d=models.Max("programme__office__debut")).values("d")),
        )

    def avec_partition(self):
        """`partition_prete` : le répertoire a au moins une partition publiée de ce chant."""
        publiees = Partition.objects.filter(chant=models.OuterRef("pk"), etat=Partition.Etat.PUBLIEE)
        return self.annotate(partition_prete=models.Exists(publiees))

    def proposes(self, moment, temps, jour, tout=False):
        """Ceux de ce moment, ou tout le répertoire avec `tout` ou sans moment.

        D'abord ceux qu'un recueil prévoit pour ce jour (l'année A/B/C ou paire/impaire avant une référence sans année), puis ceux de ce temps liturgique, puis ceux de toute l'année.
        """
        du_moment = models.Exists(Chant.moments.through.objects.filter(chant=models.OuterRef("pk"), moment=moment))
        if moment and not tout:
            self = self.filter(du_moment)
        prevus = Reference.objects.filter(chant=models.OuterRef("pk"), nature=Reference.Nature.CELEBRATION)
        du_jour = reduce(or_, (models.Q(numero__iexact=nom) for nom in noms_du_jour(jour)))
        de_l_annee = reduce(or_, (models.Q(numero__iexact=nom) for nom in noms_du_jour(jour) if separer_annee(nom)[1] is not None), models.Q(pk=None))
        du_temps = Chant.temps.through.objects.filter(chant=models.OuterRef("pk"))
        return self.annotate(
            du_moment=du_moment,
            du_jour=models.Exists(prevus.filter(du_jour)),
            de_l_annee=models.Exists(prevus.filter(de_l_annee)),
            du_temps=models.Case(
                models.When(models.Exists(du_temps.filter(temps__in=temps)), then=2),
                models.When(~models.Exists(du_temps), then=1),
                default=0,
            ),
        ).order_by("-du_moment", "-du_jour", "-de_l_annee", "-du_temps", Lower("titre"), "pk")

    def pour_reunion(self, office):
        """Après `avec_usage` et `proposes`, dont l'ordre reste premier : ensuite, un chant chanté récemment descend, un chant bien connu remonte."""
        vrai = lambda **condition: models.Case(models.When(**condition, then=True), default=False, output_field=models.BooleanField())  # noqa: E731
        reglages = Instance.objects.get()
        depuis = office.debut - timedelta(weeks=reglages.chante_recemment_semaines)
        return self.annotate(recent=vrai(derniere__gte=depuis), connu=vrai(fois__gte=reglages.bien_connu_fois)).order_by(
            "-du_moment", "-du_jour", "-de_l_annee", "-du_temps", "recent", "-connu", Lower("titre"), "pk"
        )

    def chercher(self, texte, paroles=True):
        """Chaque mot doit se trouver dans la fiche ou les paroles, sans tenir compte des accents ni des majuscules.

        Ou bien tout le texte est une référence de recueil : « ABC 123 ».
        """
        texte = texte.replace("\0", "")  # refusé par la base
        chants = self
        reference = Concat("recueil__sigle", models.Value(" "), "numero")
        references = Reference.objects.annotate(texte=reference).filter(texte__icontains=" ".join(texte.split()))
        par_reference = models.Q(pk__in=references.values("chant")) if texte else models.Q()
        champs = ("titre", "messe", *Chant.CREDITS, "cote", "note") + (("paroles",) if paroles else ())
        for mot in list(dict.fromkeys(texte.split()))[:10]:  # plafond : chaque mot parcourt toutes les paroles
            trouve = models.Q()
            for champ in champs:
                trouve |= models.Q(**{f"{champ}__unaccent__icontains": mot})
            chants = chants.filter(trouve | par_reference)
        return chants

    def ressemblants(self, titre, messe=""):
        """Titres proches. Deux messes renseignées et différentes : ce ne sont pas les mêmes chants."""
        if messe:
            self = self.filter(models.Q(messe="") | models.Q(messe__unaccent__iexact=messe))
        ecart = TrigramSimilarity(Unaccent(Lower("titre")), Unaccent(Lower(models.Value(titre))))
        return self.annotate(ressemblance=ecart).filter(ressemblance__gte=0.5).order_by("-ressemblance", "pk")


class Chant(models.Model):
    """Un chant n'existe qu'une fois ; un psaume avec deux musiques fait deux fiches."""

    # Rôle : son nom pour tout le chant, pour le refrain seul, pour les couplets.
    ROLES = {
        "auteur": (_("Auteur du texte"), _("Texte du refrain"), _("Texte des couplets")),
        "compositeur": (_("Compositeur"), _("Musique du refrain"), _("Musique des couplets")),
        "arrangeur": (_("Arrangeur"), _("Arrangeur du refrain"), _("Arrangeur des couplets")),
        "harmonisateur": (_("Harmonisation"), _("Harmonisation du refrain"), _("Harmonisation des couplets")),
    }
    CREDITS = tuple(champ for role in ROLES for champ in (role, f"{role}_couplets"))

    titre = models.CharField(_("titre"), max_length=200)
    messe = models.CharField(
        _("ordinaire de messe"), max_length=200, blank=True, help_text=_("Facultatif : pour un chant de l'ordinaire, le nom de son ordinaire de messe.")
    )
    auteur = models.CharField(_("auteur du texte"), max_length=200, blank=True)
    compositeur = models.CharField(_("compositeur"), max_length=200, blank=True)
    arrangeur = models.CharField(_("arrangeur"), max_length=200, blank=True)
    harmonisateur = models.CharField(_("harmonisation"), max_length=200, blank=True)
    # Remplis seulement s'ils diffèrent : sinon, les champs précédents valent pour tout le chant.
    auteur_couplets = models.CharField(_("texte des couplets"), max_length=200, blank=True)
    compositeur_couplets = models.CharField(_("musique des couplets"), max_length=200, blank=True)
    arrangeur_couplets = models.CharField(_("arrangeur des couplets"), max_length=200, blank=True)
    harmonisateur_couplets = models.CharField(_("harmonisation des couplets"), max_length=200, blank=True)
    cote = models.CharField(_("cote"), max_length=50, blank=True, help_text=_("Ex. : celle de la fiche d'origine."))
    langue = models.CharField(_("langues"), max_length=200, blank=True)  # « Français, Latin »
    moments = models.ManyToManyField(Moment, blank=True, verbose_name=_("moments"))
    temps = models.ManyToManyField(
        Temps, blank=True, verbose_name=_("temps liturgiques"), help_text=_("Aucun : le chant convient toute l'année.")
    )
    paroles = models.TextField(
        _("paroles"),
        blank=True,
        help_text=_("Relevées dans le PDF quand il contient du texte. D'un PDF scanné, rien ne peut l'être : saisissez-les."),
    )
    paroles_relevees = models.BooleanField(default=False, editable=False)  # par l'application, donc à vérifier
    note = models.TextField(_("note"), blank=True, help_text=_("Visible par toutes les personnes qui voient le chant."))
    archive = models.BooleanField(default=False, editable=False)

    objects = ChantQuerySet.as_manager()

    class Meta:
        verbose_name = _("chant")
        ordering = [Lower("titre"), "pk"]
        default_permissions = ()
        permissions = [
            ("voir_partitions", N("Voir les partitions")),
            ("gerer_repertoire", N("Gérer le répertoire")),
        ]

    def __str__(self):
        """« Titre · messe » : partout où le chant est nommé, les homonymes restent distincts."""
        return f"{self.titre} · {self.messe}" if self.messe else self.titre

    @property
    def credits(self):
        """[(rôle, nom)] de ce qui est rempli."""
        noms = {}
        for role, (tout, refrain, couplets) in self.ROLES.items():
            noms[role] = refrain if getattr(self, f"{role}_couplets") else tout
            noms[f"{role}_couplets"] = couplets
        return [(noms[champ], getattr(self, champ)) for champ in self.CREDITS if getattr(self, champ)]

    @property
    def signature(self):
        """« Auteur / compositeur / arrangeur · cote », sans répéter un nom identique."""
        noms = " / ".join(dict.fromkeys(n for n in (getattr(self, champ) for champ in self.CREDITS) if n))
        return " · ".join(t for t in (noms, self.cote) if t)

    @property
    def premiere_reference(self):
        """Celle montrée devant le titre, pour distinguer les homonymes."""
        return next(iter(self.reference_set.all()), None)

    @property
    def nom_complet(self):
        """« Sigle numéro · titre », pour les listes en texte seul."""
        return f"{self.premiere_reference} · {self}" if self.premiere_reference else str(self)

    @property
    def details(self):
        """La signature et les autres références, sous la première montrée devant le titre."""
        return " · ".join(t for t in (self.signature, *map(str, self.reference_set.all()[1:])) if t)

    @property
    def usage(self):
        """Après `avec_usage`."""
        if not self.fois:
            return _("Jamais chanté")
        texte = ngettext("Chanté %(n)d fois, le %(date)s", "Chanté %(n)d fois, la dernière le %(date)s", self.fois)
        return texte % {"n": self.fois, "date": date_format(timezone.localtime(self.derniere), "j F Y")}

    @property
    def langues_affichees(self):
        return afficher(self.langue)

    def absorber(self, autre):
        """Reprend tout ce qui dépend d'une fiche en double, puis la supprime. Les champs remplis ici restent."""
        for champ in self.ROLES:  # les couplets ne s'ajoutent pas à un refrain venu de l'autre fiche
            if getattr(self, champ):
                setattr(autre, f"{champ}_couplets", "")
        for champ in ("messe", *self.CREDITS, "cote", "langue", "note"):
            setattr(self, champ, getattr(self, champ) or getattr(autre, champ))
        if autre.paroles and not self.paroles:
            self.paroles, self.paroles_relevees = autre.paroles, autre.paroles_relevees
        self.save()
        self.moments.add(*autre.moments.all())
        if self.temps.exists():  # sans temps, elle vaut pour toute l'année et le reste
            self.temps.add(*autre.temps.all())
        # Un programme en cours de saisie contient peut-être l'autre fiche : son enregistrement sera refusé.
        Programme.objects.filter(pk__in=autre.ligne_set.values("programme")).update(version=models.F("version") + 1)
        for r in autre.reference_set.all():
            if jumelle := self.reference_set.filter(recueil=r.recueil_id, numero=r.numero).first():
                if jumelle.premiere:
                    if r.premiere:
                        Ligne.objects.filter(partition=r.partition).update(partition=jumelle.partition)
                        for x in ChantRecueil.objects.filter(partitions__reference=r):
                            x.partitions.add(jumelle.partition)
                    r.delete()
                else:
                    jumelle.delete()
        if self.partition_set.filter(par_defaut=True).exists():
            autre.partition_set.update(par_defaut=False)
        autre.partition_set.update(chant=self)
        autre.reference_set.update(chant=self)
        autre.ligne_set.update(chant=self)
        for x in autre.chantrecueil_set.all():
            if jumelle := self.chantrecueil_set.filter(recueil=x.recueil_id).first():
                jumelle.partitions.add(*x.partitions.all())
                x.delete()
        autre.chantrecueil_set.update(chant=self)
        autre.delete()


def chemin(objet, _nom):
    """Nom de fichier sans rapport avec le titre : il ne dit rien et ne se devine pas."""
    return f"{objet._meta.model_name}s/{get_random_string(24)}.pdf"


def chemin_couverture(_objet, _nom):
    return f"couvertures/{get_random_string(24)}.jpg"


def chemin_zip(objet, nom):
    return chemin(objet, nom).removesuffix("pdf") + "zip"


class Recueil(models.Model):
    """Recueil papier. Scanné en entier, chaque ligne de son sommaire peut en donner les pages."""

    nom = models.CharField(_("nom"), max_length=200)
    sigle = models.CharField(_("sigle"), max_length=20, unique=True, help_text=_("Court : il précède le numéro, « ABC 123 »."))
    fichier = models.FileField(
        _("PDF du recueil entier"), upload_to=chemin, blank=True, help_text=_("Facultatif, si le recueil est scanné.")
    )
    pages = models.PositiveSmallIntegerField(default=0, editable=False)
    categorie = models.CharField(_("catégorie"), max_length=200, blank=True, help_text=_("Facultatif : sert à grouper les recueils."))
    image = models.FileField(_("image de couverture"), upload_to=chemin_couverture, blank=True)  # sans elle : la première page du PDF
    annexe_de = models.ForeignKey(
        "self",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="annexes",
        verbose_name=_("annexe de"),
        help_text=_("Facultatif : le recueil principal, par exemple pour un cahier de contrechants. Une annexe n'a pas elle-même d'annexe."),
    )

    class Meta:
        verbose_name = _("recueil")
        ordering = ["nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom

    def clean(self):
        if self.annexe_de and (self.annexe_de == self or self.annexe_de.annexe_de_id or self.pk and self.annexes.exists()):
            raise ValidationError(_("Un recueil qui a des annexes ne peut pas en devenir une, et une annexe ne peut pas avoir d'annexe."))

    def sommaire(self):
        """Dans l'ordre naturel des numéros et références (2, 10, 10 bis), puis selon l'année liturgique pour les célébrations."""
        noms = noms_liturgiques()

        def cle(r):
            if r.nature == Reference.Nature.CELEBRATION:
                nom, _annee = separer_annee(r.numero)
                return 1, noms.get(nom, (SANCTORAL + 1, 0)), simple(r.numero)
            return 0, [(0, int(m), "") if m.isdecimal() else (1, 0, m) for m in re.findall(r"\d+|\D+", r.numero.casefold())]

        return sorted(self.reference_set.select_related("chant", "recueil"), key=cle)


class RecueilPersonnalise(models.Model):
    """Choix de chants et de partitions déjà présents, dans l'ordre voulu."""

    titre = models.CharField(_("titre"), max_length=200)
    sous_titre = models.CharField(_("sous-titre"), max_length=200, blank=True)
    lieu = models.CharField(_("lieu"), max_length=200, blank=True)
    date = models.DateField(_("date"), null=True, blank=True)

    class Meta:
        verbose_name = _("recueil personnalisé")
        ordering = ["titre", "pk"]
        default_permissions = ()

    def __str__(self):
        return self.titre

    def lignes(self):
        """Dans l'ordre, chacune avec ses `partitions_choisies` encore publiées."""
        choisies = models.Prefetch("partitions", Partition.objects.filter(etat=Partition.Etat.PUBLIEE).select_related("reference__recueil"), "partitions_choisies")
        return self.chantrecueil_set.select_related("chant").prefetch_related(choisies)


class ChantRecueil(models.Model):
    """Un chant d'un recueil personnalisé et les partitions retenues."""

    journal_sans = True  # inscrit avec son recueil

    recueil = models.ForeignKey(RecueilPersonnalise, models.CASCADE)
    ordre = models.PositiveSmallIntegerField()
    chant = models.ForeignKey("Chant", models.PROTECT)
    partitions = models.ManyToManyField("Partition", blank=True)

    class Meta:
        ordering = ["ordre", "pk"]
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["recueil", "chant"], name="chant_unique_par_recueil")]


class Reference(models.Model):
    """Ligne du sommaire d'un recueil. Avec des pages, elle donne au chant une partition."""

    class Nature(models.TextChoices):
        NUMERO = "numero", _("Numéro")
        REFERENCE = "reference", _("Référence")
        CELEBRATION = "celebration", _("Célébration")

    recueil = models.ForeignKey(Recueil, models.CASCADE)
    chant = models.ForeignKey(Chant, models.CASCADE, verbose_name=_("chant"))
    nature = models.CharField(_("repérer par"), max_length=15, choices=Nature.choices, default=Nature.NUMERO)
    numero = models.CharField(_("numéro"), max_length=200)  # ou une référence libre, ou le nom d'une célébration, selon `nature`
    premiere = models.PositiveSmallIntegerField(
        _("de la page"),
        null=True,
        blank=True,
        help_text=_("Pages comptées dans le PDF, pas celles imprimées. Vide : pas de partition."),
    )
    derniere = models.PositiveSmallIntegerField(
        _("à la page"), null=True, blank=True, help_text=_("Vide : une seule page.")
    )

    class Meta:
        verbose_name = _("ligne de sommaire")
        ordering = ["recueil", "pk"]
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=["recueil", "numero", "chant"],
                name="reference_unique",
                violation_error_message=_("Ce chant a déjà ce numéro dans ce recueil."),
            )
        ]

    def __str__(self):
        return f"{self.recueil.sigle}{', ' if self.nature == self.Nature.CELEBRATION else ' '}{self.numero}"

    def clean(self):
        if not self.premiere:
            self.premiere = self.derniere = None
            return
        self.derniere = self.derniere or self.premiere
        if not self.recueil.fichier:
            raise ValidationError({"premiere": _("Ce recueil n'a pas de PDF : laissez les pages vides.")})
        if not self.premiere <= self.derniere <= self.recueil.pages:
            texte = _("Ces pages n'existent pas : le PDF en compte %d.") % self.recueil.pages
            raise ValidationError({"premiere": texte})

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.premiere:
            pages = self.derniere - self.premiere + 1
            Partition.objects.update_or_create(reference=self, defaults={"chant": self.chant, "pages": pages})
        else:
            siennes = Partition.objects.filter(reference=self)
            relayer(siennes)
            siennes.delete()


class PartitionQuerySet(models.QuerySet):
    def visibles(self, utilisateur):
        """Les siennes, celles du répertoire si on a le droit de le voir, et les demandes si on les traite."""
        vues = models.Q(proprietaire=utilisateur)
        if utilisateur.has_perm("repertoire.voir_partitions"):
            vues |= models.Q(etat=Partition.Etat.PUBLIEE)
        else:  # ce que contient le PDF de ses offices
            siennes = Ligne.objects.destinees(utilisateur)
            vues |= models.Q(pk__in=siennes.values("partition"), etat=Partition.Etat.PUBLIEE)
            postes = Poste.objects.filter(personne=utilisateur, office__publie=True, office__programme__publie=True, office__programmepdf=None)
            reservees = postes.filter(
                office__programme__ligne__chant__partition__fonctions=models.F("fonction"),
                office__programme__ligne__chant__partition__etat=Partition.Etat.PUBLIEE,
            )
            vues |= models.Q(pk__in=reservees.values("office__programme__ligne__chant__partition"))
        if utilisateur.has_perm("repertoire.publier_partitions"):
            vues |= models.Q(etat=Partition.Etat.DEMANDEE)
        return self.filter(vues)

    def modifiables(self, utilisateur):
        """Les siennes tant qu'elles ne sont pas publiées ; celles du répertoire pour qui le gère."""
        vues = models.Q(proprietaire=utilisateur) & ~models.Q(etat=Partition.Etat.PUBLIEE)
        if utilisateur.has_perm("repertoire.gerer_repertoire"):
            vues |= models.Q(etat=Partition.Etat.PUBLIEE)
        return self.filter(vues)


def servies(partitions):
    """Lignes des programmes passés qui utilisent ces partitions."""
    office = {"publie": True, "annule": False, "fin__lt": timezone.now()}
    return Ligne.objects.filter(
        partition__in=partitions, programme__publie=True, **{f"programme__office__{nom}": v for nom, v in office.items()}
    )


def restantes(partitions):
    return Partition.objects.filter(etat=Partition.Etat.PUBLIEE).exclude(pk__in=partitions)


def indispensables(partitions):
    """Chants déjà chantés qui n'auraient plus aucune partition sans celles-ci. Aucun si l'administrateur permet de tout supprimer."""
    if not Instance.objects.get().partitions_protegees:
        return Chant.objects.none()
    return Chant.objects.filter(pk__in=servies(partitions).values("chant")).exclude(pk__in=restantes(partitions).values("chant"))


def relayer(partitions):
    """Avant de les supprimer : les programmes passés prennent une autre partition du même chant, commune si possible."""
    for ligne in servies(partitions):
        autres = restantes(partitions).filter(chant=ligne.chant_id).annotate(n=models.Count("fonctions")).order_by("n", "-par_defaut", "pk")
        Ligne.objects.filter(pk=ligne.pk).update(partition=autres.first())


class Partition(models.Model):
    """PDF déposé, ou pages d'un recueil (`reference`). Avec un propriétaire, elle passe en premier dans ses programmes, même une fois publiée."""

    class Etat(models.TextChoices):
        PERSONNELLE = "personnelle", _("Personnelle")
        DEMANDEE = "demandee", _("Publication demandée")
        PUBLIEE = "publiee", _("Publiée")

    chant = models.ForeignKey(Chant, models.CASCADE)
    fichier = models.FileField(_("fichier PDF"), upload_to=chemin)
    reference = models.OneToOneField(Reference, models.CASCADE, null=True, editable=False)
    pages = models.PositiveSmallIntegerField(editable=False)
    libelle = models.CharField(_("libellé"), max_length=100, blank=True, help_text=_("Ex. : SATB, Orgue, Trompette en si bémol."))
    fonctions = models.ManyToManyField(
        Fonction,
        blank=True,
        verbose_name=_("réservée aux fonctions"),
        help_text=_("Dans un programme, ces personnes la reçoivent à la place de la partition commune. Aucune : pour tous."),
    )
    note = models.CharField(
        _("note"), max_length=300, blank=True, help_text=_("Ex. : droits d'auteur, arrangement. Simple information.")
    )
    etat = models.CharField(max_length=15, choices=Etat.choices, default=Etat.PUBLIEE, editable=False)
    proprietaire = models.ForeignKey(Utilisateur, models.CASCADE, null=True, editable=False)

    # Devant les autres partout où l'on prend la première ; les réservées et les invisibles restent écartées comme avant.
    par_defaut = models.BooleanField(_("par défaut"), default=False, editable=False)

    objects = PartitionQuerySet.as_manager()

    class Meta:
        verbose_name = _("partition")
        ordering = ["-par_defaut", "libelle", "pk"]
        default_permissions = ()
        permissions = [("publier_partitions", N("Publier les partitions proposées"))]

    def __str__(self):
        return f"{self.chant} – {self.nom}" if self.nom else str(self.chant)

    @property
    def nom(self):
        return self.libelle or str(self.reference or "")

    @property
    def titre_lecteur(self):
        """« Sigle numéro · titre » quand la partition vient d'un recueil."""
        return f"{self.reference} · {self.chant}" if self.reference_id else str(self)


class Depot(models.Model):
    """Fichier d'un dépôt en lot, en attente de vérification par la personne qui l'a envoyé."""

    journal_sans = True

    auteur = models.ForeignKey(Utilisateur, models.CASCADE)
    fichier = models.FileField(upload_to=chemin)
    titre = models.CharField(max_length=200)
    pages = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["pk"]
        default_permissions = ()

    def ranger(self, chant, libelle):
        """Le fichier ne bouge pas : il passe à la partition."""
        partition = Partition(chant=chant, fichier=self.fichier.name, pages=self.pages, libelle=libelle)
        partition.relever_ensuite = True  # un lot entier : ses paroles ne font pas attendre la page
        partition.save()
        self.fichier = ""
        self.delete()
        return partition


class Import(models.Model):
    """Répertoire importé d'une autre instance (`importation`), ou en attente de confirmation (`fait_le` vide, zip gardé)."""

    journal_sans = True  # inscrit par les vues

    auteur = models.ForeignKey(Utilisateur, models.SET_NULL, null=True)
    nom = models.CharField(max_length=200)  # du fichier envoyé
    fichier = models.FileField(upload_to=chemin_zip, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)
    fait_le = models.DateTimeField(null=True)
    # Ce qu'il a ajouté, pour le défaire : {"chants": {pk: empreinte}, "recueils": …}, voir `importation._ajouter`.
    contenu = models.JSONField(default=dict)

    class Meta:
        verbose_name = _("import")
        ordering = ["-pk"]
        default_permissions = ()

    def __str__(self):
        return self.nom

    @property
    def nombre(self):
        return len(self.contenu.get("chants", {}))


class ProgrammePdf(models.Model):
    """Programme fait hors de l'application. Tant qu'il existe, il masque le `Programme` de l'office, qui est conservé."""

    journal_sans = True  # inscrit par les vues : un extérieur peut l'envoyer

    office = models.OneToOneField(Office, models.CASCADE)
    fichier = models.FileField(
        _("fichier PDF"),
        upload_to=chemin,
        help_text=_("Un seul PDF, montré à la place du programme saisi. Il est visible dès l'envoi par les personnes qui ont accès à l'office."),
    )
    pages = models.PositiveSmallIntegerField(editable=False)

    class Meta:
        verbose_name = _("programme en PDF")
        default_permissions = ()

    def __str__(self):
        return str(self.office)


@receiver(models.signals.post_delete, sender=ProgrammePdf)
@receiver(models.signals.post_delete, sender=Recueil)
@receiver(models.signals.post_delete, sender=Depot)
@receiver(models.signals.post_delete, sender=Import)
@receiver(models.signals.post_delete, sender=Partition)
def effacer_fichier(instance, **kwargs):
    """Aussi quand la suppression vient d'ailleurs (chant supprimé). Une fois la base enregistrée."""
    retirer(instance.fichier.storage, instance.fichier.name)


@receiver(models.signals.post_delete, sender=Recueil)
def effacer_couverture(instance, **kwargs):
    retirer(instance.image.storage, instance.image.name)
    retirer(instance.fichier.storage, vignette(instance.fichier.name))


@receiver(models.signals.post_save, sender=Partition)
def relever_paroles(instance, **kwargs):
    """Remplit les paroles encore vides. Jamais depuis une partition personnelle : la fiche est commune."""
    chant = Chant.objects.filter(pk=instance.chant_id, paroles="")
    if instance.etat == Partition.Etat.PUBLIEE and chant.exists():
        ensuite = getattr(instance, "relever_ensuite", False)
        if not ensuite and (texte := relever(lambda: pages_de(instance), titre=instance.chant.titre)):
            chant.update(paroles=texte, paroles_relevees=True)
        elif ensuite or ocr_possible():  # un scan : plusieurs secondes par page, hors de la requête
            transaction.on_commit(lambda: FILE.submit(relever_scan, instance.pk))


def relever_scan(pk):
    try:
        partitions = Partition.objects.filter(pk=pk, etat=Partition.Etat.PUBLIEE, chant__paroles="")
        if p := partitions.select_related("chant", "reference__recueil").first():
            if texte := relever(lambda: pages_de(p), titre=p.chant.titre) or relever(lambda: pages_de(p), ocr=True, titre=p.chant.titre):
                Chant.objects.filter(pk=p.chant_id, paroles="").update(paroles=texte, paroles_relevees=True)
    finally:
        connections.close_all()  # ce fil a sa propre connexion


@receiver(models.signals.pre_delete, sender=Fonction)
def garder_fonction(instance, **kwargs):
    """Sans elle, une partition qui lui est réservée deviendrait celle de tous."""
    if partitions := set(instance.partition_set.all()):
        raise models.ProtectedError(_("Fonction utilisée par des partitions"), partitions)


def retirer(stockage, nom):
    if nom:
        transaction.on_commit(lambda: stockage.delete(nom))


class ProgrammeType(models.Model):
    """Moments recopiés dans un nouveau programme, pour un type d'office."""

    type = models.OneToOneField(TypeOffice, models.CASCADE)
    lectures = models.BooleanField(
        _("montrer les lectures de la messe"),
        default=False,
        help_text=_("Leurs références s'affichent à côté du programme, pour choisir les chants."),
    )

    class Meta:
        verbose_name = _("programme type")
        default_permissions = ()

    def __str__(self):
        return str(self.type)

    @property
    def moments(self):
        """Dans l'ordre du programme type, qui peut différer de celui des moments."""
        return Moment.objects.filter(lignetype__programme=self).order_by("lignetype__ordre")

    def remplacer(self, moments):
        self.lignetype_set.all().delete()
        for moment in moments:
            self.lignetype_set.create(moment=moment)

    def copier(self, source):
        """Moments et règles d'un autre programme type."""
        self.remplacer(source.moments)
        for x in source.lignetype_set.all():
            self.lignetype_set.filter(moment=x.moment_id).update(jours=x.jours, sauf_avent=x.sauf_avent, sauf_careme=x.sauf_careme, sauf_octave=x.sauf_octave)

    def moments_du_jour(self, genre):
        """Moments prévus un jour de ce genre (`planning.liturgie.genres`)."""
        return [x.moment for x in self.lignetype_set.select_related("moment") if x.prevu(*genre)]

    def regles_habituelles(self):
        """[(ligne sans règle, règle habituelle de la messe)] ; vide si ce programme n'est pas celui d'une messe."""
        from .apps import REGLES_MESSE

        lignes = list(self.lignetype_set.select_related("moment"))
        if not self.lectures and not any(x.moment.nom in traductions("Gloria", MOMENT) for x in lignes):
            return []
        return [(x, regle) for nom, regle in REGLES_MESSE.items() for x in lignes if x.moment.nom in traductions(nom, MOMENT) and not x.regle]


class LigneType(Ordonnee, SelonLeJour):
    """Un moment du programme type, rangé à la main (`views.ranger`, dans les limites du programme type)."""

    programme = models.ForeignKey(ProgrammeType, models.CASCADE)
    moment = models.ForeignKey(Moment, models.CASCADE)
    sauf_octave = models.BooleanField(_("sauf en semaine dans l'octave de Pâques"), default=False)

    class Meta:
        ordering = ["ordre"]
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["programme", "moment"], name="moment_unique_par_programme_type")]

    def __str__(self):
        return str(self.moment)

    @property
    def regle(self):
        if not self.sauf_octave:
            return super().regle
        return ", ".join([super().regle or _("Tous les jours"), _("sauf octave de Pâques")])

    def prevu(self, nature, saison):
        return not (self.sauf_octave and saison == "octave") and super().prevu(nature, saison)


class Lectures(models.Model):
    """Références des lectures d'un office, reprises d'AELF ou tapées. Texte libre, une par ligne. Jamais un texte d'AELF."""

    journal_detail = True
    journal_ignores = {"aelf"}

    office = models.OneToOneField(Office, models.CASCADE)
    texte = models.TextField(blank=True)
    aelf = models.CharField(max_length=60, blank=True, editable=False)  # reprises d'AELF : voir `programme.cle_aelf` ; vide : tapées

    class Meta:
        verbose_name = _("lectures")
        default_permissions = ()

    @property
    def est_passe(self):
        return self.office.est_passe

    @property
    def affiche(self):
        """`texte` où les groupes de versets après le premier ne se coupent pas (espaces insécables)."""
        lignes = []
        for ligne in self.texte.split("\n"):
            debut, virgule, suite = ligne.partition(", ")
            lignes.append(debut + virgule + re.sub(r", (?=\d)", ",\u00a0", suite))
        return "\n".join(lignes)

    def __str__(self):
        return str(self.office)


class Programme(models.Model):
    """Chants d'un office. Sa composition se trouve dans `programme`."""

    journal_ignores = {"version"}

    office = models.OneToOneField(Office, models.CASCADE)
    publie = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=0)  # change à chaque enregistrement : évite d'écraser celui d'un autre

    class Meta:
        verbose_name = _("programme")
        default_permissions = ()
        permissions = [("composer_programmes", N("Composer les programmes"))]

    @property
    def est_passe(self):
        return self.office.est_passe

    def __str__(self):
        return str(self.office)


class LigneQuerySet(models.QuerySet):
    def destinees(self, personne):
        """Lignes des programmes publiés, et non masqués par un PDF, où cette personne est attendue."""
        offices = Poste.objects.filter(personne=personne, office__publie=True).values("office")
        return self.filter(programme__publie=True, programme__office__in=offices, programme__office__programmepdf=None)


class Ligne(models.Model):
    """Un chant à un moment, ou un simple texte (« Silence »). Deux chants au même moment font deux lignes."""

    journal_sans = True  # inscrite avec son programme

    programme = models.ForeignKey(Programme, models.CASCADE)
    ordre = models.PositiveSmallIntegerField()
    moment = models.ForeignKey(Moment, models.PROTECT, null=True)
    libre = models.CharField(max_length=100, blank=True)  # nom d'un moment tapé à la main, sans `moment`
    chant = models.ForeignKey(Chant, models.PROTECT, null=True)
    partition = models.ForeignKey(Partition, models.SET_NULL, null=True)
    partagee = models.BooleanField(default=False)  # sans `partition` : reprend celle du moment `moment.partage`, voir `relier`
    texte = models.CharField(max_length=300, blank=True)

    objects = LigneQuerySet.as_manager()

    class Meta:
        ordering = ["ordre", "pk"]
        default_permissions = ()

    @property
    def nom_moment(self):
        return self.libre or str(self.moment or "")

    @property
    def remplie(self):
        """Un chant, un texte, ou la partition reprise d'une autre ligne (`relier` d'abord)."""
        return bool(self.chant_id or self.texte or getattr(self, "source", None))


def relier(lignes):
    """Donne à chaque ligne sa `source` : celle dont elle reprend la partition, ou None. Demande tout le programme.

    La plus proche avant elle, sinon la première après ; jamais une ligne qui en reprend une elle-même.
    """
    for n, x in enumerate(lignes):
        x.source = None
        if x.partagee and x.moment and x.moment.partage_id:
            possible = lambda y: y.moment_id == x.moment.partage_id and y.chant_id and not y.partagee  # noqa: B023, E731
            x.source = next((y for y in [*reversed(lignes[:n]), *lignes[n + 1 :]] if possible(y)), None)
    return lignes


def _plat(texte):
    """Sans accents ni majuscules, un caractère pour un caractère : les positions restent celles du texte d'origine."""
    return "".join(unicodedata.normalize("NFD", c)[0].lower()[0] for c in texte)


def avec_extraits(chants, texte):
    """Donne à un chant trouvé par ses paroles un `extrait` du passage ; rien si la fiche seule contient tous les mots.

    Références à précharger. À n'appeler que pour une personne connectée qui voit les paroles.
    """
    chants, mots = list(chants), _plat(texte).split()
    for c in chants if mots else ():
        fiche = _plat(" ".join([c.titre, c.messe, *(getattr(c, n) for n in Chant.CREDITS), c.cote, c.note, *map(str, c.reference_set.all())]))
        absent = next((m for m in mots if m not in fiche), None)
        paroles = " ".join(c.paroles.split())
        if absent and (i := _plat(paroles).find(absent)) >= 0:
            debut, fin = max(0, i - 30), i + len(absent) + 50
            c.extrait = ("…" if debut else "") + paroles[debut:fin].strip() + ("…" if fin < len(paroles) else "")
    return chants
