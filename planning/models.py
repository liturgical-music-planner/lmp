from collections import Counter
from pathlib import Path
from datetime import UTC, date, datetime, time, timedelta

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils.crypto import get_random_string
from django.forms.utils import from_current_timezone
from django.utils import timezone
from django.utils.dates import MONTHS, WEEKDAYS
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop as N

from socle.langues import traductions
from socle.models import Chargee, Coloree, Instance, Lieu, Mineure, Ordonnee, Utilisateur, trier

from .langues import plusieurs_langues

DUREE = [MinValueValidator(1), MaxValueValidator(24 * 60)]
# Dans l'ordre d'affichage. En ajouter une ici suffit.
LANGUES = {
    "FR": _("Français"),
    "IT": _("Italien"),
    "ES": _("Espagnol"),
    "EN": _("Anglais"),
    "DE": _("Allemand"),
    "NL": _("Néerlandais"),
    "PT": _("Portugais"),
    "PL": _("Polonais"),
    "LA": _("Latin"),
    # Les autres, par ordre alphabétique ; les chants d'office s'enregistrent avec ces codes (ISO 639-1).
    "SQ": _("Albanais"),
    "AR": _("Arabe"),
    "HY": _("Arménien"),
    "EU": _("Basque"),
    "BR": _("Breton"),
    "BG": _("Bulgare"),
    "CA": _("Catalan"),
    "ZH": _("Chinois"),
    "KO": _("Coréen"),
    "CO": _("Corse"),
    "HR": _("Croate"),
    "DA": _("Danois"),
    "ET": _("Estonien"),
    "FI": _("Finnois"),
    "KA": _("Géorgien"),
    "EL": _("Grec"),
    "HE": _("Hébreu"),
    "HI": _("Hindi"),
    "HU": _("Hongrois"),
    "ID": _("Indonésien"),
    "GA": _("Irlandais"),
    "IS": _("Islandais"),
    "JA": _("Japonais"),
    "RW": _("Kinyarwanda"),
    "LV": _("Letton"),
    "LN": _("Lingala"),
    "LT": _("Lituanien"),
    "LB": _("Luxembourgeois"),
    "MG": _("Malgache"),
    "MT": _("Maltais"),
    "NO": _("Norvégien"),
    "OC": _("Occitan"),
    "FA": _("Persan"),
    "RO": _("Roumain"),
    "RU": _("Russe"),
    "SR": _("Serbe"),
    "SK": _("Slovaque"),
    "SL": _("Slovène"),
    "SV": _("Suédois"),
    "SW": _("Swahili"),
    "CS": _("Tchèque"),
    "TA": _("Tamoul"),
    "TR": _("Turc"),
    "UK": _("Ukrainien"),
    "VI": _("Vietnamien"),
    "WO": _("Wolof"),
}


class Fonction(Ordonnee):
    """Fonction, et donc poste tenu pendant un office : chantre, organiste…"""

    nom = models.CharField(_("nom"), max_length=100, unique=True)
    inclut = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="incluse_dans",
        verbose_name=_("inclut aussi"),
        help_text=_(
            "Qui a cette fonction est aussi proposé pour celles-ci. "
            "Ex. : un chef de chœur est forcément chantre, l'inverse n'est pas vrai."
        ),
    )
    personnes = models.ManyToManyField(Utilisateur, related_name="competences")
    # Un modèle de droits porte ses fonctions : l'attribuer à un compte les lui donne (voir `synchroniser`).
    modeles = models.ManyToManyField(Group, blank=True, related_name="fonctions", verbose_name=_("modèles de droits"))
    # Celles de `personnes` données par un modèle, donc retirées avec lui ; les autres (cochées à la main) restent.
    par_modeles = models.ManyToManyField(Utilisateur, blank=True, related_name="competences_par_modeles", editable=False)
    compose = models.BooleanField(
        _("compose le programme de ses offices"),
        default=False,
        help_text=_("Qui tient ce poste à un office peut en choisir les chants, même sans droit particulier."),
    )

    class Meta:
        verbose_name = _("fonction")
        ordering = ["ordre", "nom"]
        default_permissions = ()
        permissions = [("gerer_competences", N("Indiquer les fonctions de chacun"))]

    def __str__(self):
        return self.nom

    def competents(self, modele):
        """Utilisateurs ou extérieurs capables de tenir cette fonction."""
        fonctions = nouvelles = {self.pk}
        while nouvelles:  # de proche en proche : ce qui l'inclut, puis ce qui inclut cela…
            nouvelles = set(Fonction.objects.filter(inclut__in=nouvelles).values_list("pk", flat=True)) - fonctions
            fonctions = fonctions | nouvelles
        return modele.objects.filter(pk__in=modele.objects.filter(competences__in=fonctions).values("pk"))


def cle(titulaire):
    return f"{'e' if isinstance(titulaire, Exterieur) else 'u'}{titulaire.pk}"


def competents(fonction):
    """{clé: personne} de ceux qu'on peut affecter à cette fonction : comptes actifs, puis extérieurs."""
    personnes = trier([*fonction.competents(Utilisateur).filter(is_active=True), *fonction.competents(Exterieur)])
    return {cle(t): t for t in sorted(personnes, key=lambda t: isinstance(t, Exterieur))}


def fonctions_tenables(personne):
    """Clés des fonctions que cette personne peut tenir : `Fonction.competents`, lu dans l'autre sens."""
    fonctions = nouvelles = set(personne.competences.values_list("pk", flat=True))
    while nouvelles:
        nouvelles = set(Fonction.objects.filter(incluse_dans__in=nouvelles).values_list("pk", flat=True)) - fonctions
        fonctions = fonctions | nouvelles
    return fonctions


def synchroniser(compte):
    """Donne au compte les fonctions de ses modèles et retire celles qu'un modèle lui avait données et que plus aucun ne porte."""
    voulues = set(Fonction.objects.filter(modeles__in=compte.groups.all()))
    avant = set(compte.competences_par_modeles.all())
    ajouts = voulues - set(compte.competences.all())
    compte.competences.add(*ajouts)
    compte.competences.remove(*(avant - voulues))
    compte.competences_par_modeles.set((avant & voulues) | ajouts)


def droits_des_fonctions(fonctions):
    """Droits que portent les modèles de ces fonctions."""
    return Permission.objects.filter(group__fonctions__in=fonctions).distinct()


def droits_a_proposer(compte, avant, apres, acteur):
    """(à octroyer, à retirer) quand `compte` passe des fonctions `avant` à `apres`. Rien sans pouvoir gérer ce compte ;
    on n'octroie que ce que l'acteur a lui-même ; on ne retire pas ce que garde une fonction restante ou un modèle du compte."""
    from socle.droits import code, peut_gerer

    if compte.is_superuser or not peut_gerer(acteur, compte):
        return [], []
    propres = set(compte.user_permissions.all())
    a_octroyer = {p for p in droits_des_fonctions(apres - avant) if p not in propres}
    permises = acteur.get_all_permissions()
    a_octroyer = {p for p in a_octroyer if acteur.is_superuser or code(p) in permises}
    gardes = set(droits_des_fonctions(apres)) | set(Permission.objects.filter(group__in=compte.groups.all()))
    a_retirer = {p for p in droits_des_fonctions(avant - apres) if p in propres and p not in gardes}
    tri = lambda ps: sorted(ps, key=lambda p: (p.content_type.app_label, p.name))
    return tri(a_octroyer), tri(a_retirer)


def doublons_email(comptes=True):
    """E-mails portés par plusieurs comptes ou extérieurs (insensible à la casse) : [(adresse, [noms])]. Ne modifie rien."""
    vus = {}
    for objet in [*(Utilisateur.objects.all() if comptes else []), *Exterieur.objects.exclude(email="")]:
        if objet.email:
            vus.setdefault(objet.email.casefold(), []).append(str(objet))
    return [(e, noms) for e, noms in vus.items() if len(noms) > 1]


def sans_fonction(compte):
    """Fonctions que les modèles du compte portent et qu'il n'a pas (décochées à la main) : pour l'en avertir."""
    return Fonction.objects.filter(modeles__in=compte.groups.all()).exclude(personnes=compte).distinct()


class GroupeOffice(models.Model):
    """Réunit plusieurs types dans un même onglet du planning."""

    nom = models.CharField(_("nom"), max_length=100, unique=True, help_text=_("Ex. : Office des heures, Messes."))

    class Meta:
        verbose_name = _("groupe d'offices")
        ordering = ["nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom


class TypeOffice(models.Model):
    """Valeurs reprises à la création d'un office ; les offices déjà créés n'en dépendent plus."""

    class Affichage(models.TextChoices):
        COLONNES = "colonnes", _("En colonnes")
        LIGNE = "ligne", _("Sur sa propre ligne")
        RESUME = "resume", _("En résumé")

    class OfficeAelf(models.TextChoices):
        """Adresses de l'API d'AELF (voir `aelf`)."""

        __empty__ = _("Aucun")
        MESSE = "messes", _("Messe")
        LECTURES = "lectures", _("Office des lectures")
        LAUDES = "laudes", _("Laudes")
        TIERCE = "tierce", _("Tierce")
        SEXTE = "sexte", _("Sexte")
        NONE = "none", _("None")
        VEPRES = "vepres", _("Vêpres")
        COMPLIES = "complies", _("Complies")

    nom = models.CharField(_("nom"), max_length=100, unique=True)
    duree = models.PositiveSmallIntegerField(_("durée en minutes"), default=60, validators=DUREE)
    lieu = models.ForeignKey(Lieu, models.PROTECT, verbose_name=_("lieu habituel"), null=True, blank=True)
    langues = models.CharField(_("langues"), max_length=100, blank=True)  # comme celles d'un office
    pluriel = models.CharField(
        _("nom au pluriel"), max_length=100, blank=True, help_text=_("Titre de l'onglet. Vide : le nom tel quel.")
    )
    groupe = models.ForeignKey(
        GroupeOffice,
        models.SET_NULL,
        verbose_name=_("groupe"),
        null=True,
        blank=True,
        help_text=_("Les types d'un même groupe partagent un onglet du planning."),
    )
    affichage = models.CharField(
        _("dans le planning du mois"), max_length=10, choices=Affichage.choices, default=Affichage.COLONNES
    )
    choix_celebration = models.BooleanField(
        _("proposer le choix de la célébration"),
        default=True,
        help_text=_("À cocher pour les messes. Décoché : l'office suit la célébration du jour."),
    )
    office_aelf = models.CharField(
        _("office AELF"),
        max_length=10,
        choices=OfficeAelf.choices,
        blank=True,
        help_text=_("Lectures proposées sur ces offices : références et textes. Aucun : rien n'est demandé à AELF."),
    )

    class Meta:
        verbose_name = _("type d'office")
        ordering = ["nom"]
        default_permissions = ()
        permissions = [("gerer_types", N("Gérer les types d'office et les fonctions"))]

    def __str__(self):
        return self.nom

    @property
    def au_pluriel(self):
        return self.pluriel or self.nom

    def besoins(self, genre=None):
        """Avec le genre d'un jour (`liturgie.genres`), ce qui est attendu ce jour-là."""
        besoins = self.besointype_set.select_related("fonction")
        return {b.fonction: b.nombre if genre is None or b.prevu(*genre) else b.autres_jours for b in besoins}

    def regler_besoins(self, besoins):
        for fonction, nombre in besoins.items():
            if nombre:
                self.besointype_set.update_or_create(fonction=fonction, defaults={"nombre": nombre})
            else:
                self.besointype_set.filter(fonction=fonction).delete()


class SelonLeJour(models.Model):
    """Jours où une ligne du type d'office s'applique. Sans règle : tous les jours."""

    class Jours(models.TextChoices):
        __empty__ = _("Tous les jours")
        DIMANCHES = "dimanches", _("Dimanches")
        SOLENNITES = "solennites", _("Dimanches et solennités")
        FETES = "fetes", _("Dimanches, solennités et fêtes")
        SEMAINE = "semaine", _("En semaine (hors solennités et fêtes)")

    NATURES = {
        Jours.DIMANCHES: {"dimanche"},
        Jours.SOLENNITES: {"dimanche", "solennite"},
        Jours.FETES: {"dimanche", "solennite", "fete"},
        Jours.SEMAINE: {"semaine"},
    }

    jours = models.CharField(_("jours concernés"), max_length=10, choices=Jours.choices, blank=True)
    sauf_avent = models.BooleanField(_("sauf pendant l'Avent"), default=False)
    sauf_careme = models.BooleanField(_("sauf pendant le Carême"), default=False)

    class Meta:
        abstract = True

    @property
    def regle(self):
        """La règle en clair ; vide s'il n'y en a pas."""
        sauf = [nom for exclu, nom in ((self.sauf_avent, _("sauf Avent")), (self.sauf_careme, _("sauf Carême"))) if exclu]
        return ", ".join(map(str, [self.get_jours_display() or _("Tous les jours"), *sauf])) if self.jours or sauf else ""

    def prevu(self, nature, saison):
        """Le genre du jour vient de `liturgie.genres`. Solennités et fêtes échappent à « sauf » ; la Semaine sainte compte avec le Carême.

        Ce qui s'efface pendant l'Avent et le Carême (le Gloria) s'efface aussi le 2 novembre, même un dimanche.
        """
        exclu = self.sauf_avent and saison == "avent" or self.sauf_careme and saison in ("careme", "sainte")
        exclu = exclu or saison == "defunts" and self.sauf_avent and self.sauf_careme
        if exclu and nature in ("dimanche", "semaine"):
            return False
        return not self.jours or nature in self.NATURES[self.jours]


class BesoinType(SelonLeJour):
    journal_sans = True

    type = models.ForeignKey(TypeOffice, models.CASCADE)
    fonction = models.ForeignKey(Fonction, models.PROTECT)
    nombre = models.PositiveSmallIntegerField()
    autres_jours = models.PositiveSmallIntegerField(_("nombre les autres jours"), default=0)  # sans effet sans règle

    class Meta:
        ordering = ["fonction"]
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["type", "fonction"], name="besoin_type_unique")]

    def en_clair(self):
        if not self.regle:
            return str(self.nombre)
        return _("%(nombre)d : %(regle)s ; %(autres)d les autres jours") % {"nombre": self.nombre, "regle": self.regle, "autres": self.autres_jours}

    def reunir(self, autre):
        """Ajoute un autre besoin. Sans règle, il compte autant tous les jours ; de deux règles différentes, celle-ci reste."""
        for b in (self, autre):
            if not b.regle:
                b.autres_jours = b.nombre
        if not self.regle:
            self.jours, self.sauf_avent, self.sauf_careme = autre.jours, autre.sauf_avent, autre.sauf_careme
        self.nombre += autre.nombre
        self.autres_jours = self.autres_jours + autre.autres_jours if self.regle else 0


class OfficeQuerySet(models.QuerySet):
    def visibles(self, utilisateur):
        if not utilisateur.has_perm("planning.voir_planning"):
            return self.filter(publie=True, pk__in=Poste.objects.filter(personne=utilisateur).values("office"))
        return self if utilisateur.has_perm("planning.voir_brouillons") else self.filter(publie=True)


class Office(models.Model):
    journal_ignores = {"note_reunion"}  # le journal a d'autres lecteurs que ceux qui composent

    type = models.ForeignKey(TypeOffice, models.PROTECT, verbose_name=_("type d'office"))
    titre = models.CharField(_("titre"), max_length=200, blank=True, help_text=_("Vide : le nom du type."))
    debut = models.DateTimeField(db_index=True)
    fin = models.DateTimeField()
    lieu = models.ForeignKey(Lieu, models.PROTECT, verbose_name=_("lieu"), null=True, blank=True)
    langues = models.CharField(_("langues"), max_length=100, blank=True)  # codes de LANGUES : « FR IT »
    note = models.TextField(_("note"), blank=True, help_text=_("Visible par toutes les personnes qui voient l'office."))
    # Notes des réunions programmes : montrées dans « Préparer les programmes » seulement, jamais ailleurs.
    note_reunion = models.TextField(blank=True, editable=False)
    publie = models.BooleanField(default=False)
    annule = models.BooleanField(default=False)
    motif_annulation = models.CharField(max_length=200, blank=True)
    serie = models.UUIDField(null=True, editable=False, db_index=True)
    # Clé de `liturgie.choix` ; vide, ou devenue sans objet après un changement de date : le jour lui-même.
    celebration = models.CharField(max_length=20, blank=True, editable=False)

    objects = OfficeQuerySet.as_manager()

    class Meta:
        verbose_name = _("office")
        ordering = ["debut", "pk"]
        default_permissions = ()
        permissions = [
            ("voir_planning", N("Voir le planning publié")),
            ("voir_brouillons", N("Voir aussi les offices en brouillon")),
            ("creer_office", N("Créer un office")),
            ("modifier_office", N("Modifier un office")),
            ("annuler_office", N("Annuler ou rétablir un office")),
            ("supprimer_office", N("Supprimer un office")),
            ("publier_planning", N("Publier le planning")),
        ]

    @property
    def est_passe(self):
        return self.fin <= timezone.now()

    def __str__(self):
        return f"{self.titre or self.type.nom} {self.initiales}".strip()

    @property
    def initiales(self):
        return f"({', '.join(self.langues.split())})" if self.langues and plusieurs_langues() else ""

    @property
    def initiales_inhabituelles(self):
        """Pour le planning : rien quand ce sont les langues de son type."""
        return "" if self.langues == self.type.langues else self.initiales

    @property
    def particularites(self):
        """Ce qui s'ajoute au nom de son type."""
        return " ".join(filter(None, [self.titre if self.titre != self.type.nom else "", self.initiales_inhabituelles]))

    def noms_langues(self):
        if not self.langues or not plusieurs_langues():
            return ""
        return ", ".join(str(LANGUES.get(code, code)) for code in self.langues.split())

    def resume(self):
        return f"{self}, {date_format(timezone.localtime(self.debut), 'l j F Y, H:i')}"

    @property
    def duree(self):
        return int((self.fin - self.debut).total_seconds() // 60)

    def placer(self, jour, heure, duree):
        """Heure locale. Refuse (ValidationError) une heure qui n'existe pas au changement d'heure."""
        self.debut = from_current_timezone(datetime.combine(jour, heure)).astimezone(UTC)
        self.fin = self.debut + timedelta(minutes=duree)

    def suivants(self):
        if not self.serie:
            return Office.objects.none()
        return Office.objects.filter(serie=self.serie, debut__gt=self.debut)

    def besoins(self):
        return dict(Counter(p.fonction for p in self.poste_set.select_related("fonction")))

    def regler_besoins(self, besoins):
        """Renvoie les postes supprimés qui étaient occupés."""
        retires = []
        for fonction, nombre in besoins.items():
            postes = list(self.poste_set.filter(fonction=fonction))
            # D'abord les postes vacants, puis ceux à confirmer, puis les derniers ajoutés.
            postes.sort(key=lambda p: (p.titulaire is not None, p.confirme, -p.pk))
            for poste in postes[: max(len(postes) - nombre, 0)]:
                if poste.titulaire:
                    retires.append(poste)
                Poste.objects.filter(pk=poste.pk).delete()
            for _i in range(nombre - len(postes)):
                self.poste_set.create(fonction=fonction)
            if not nombre:  # plus aucun poste : la proposition ne pourrait qu'échouer
                self.candidature_set.filter(fonction=fonction).delete()
        return retires


class Exterieur(Coloree, Chargee, Mineure):
    """Personne sans compte, appelée ponctuellement."""

    journal_secrets = {"email", "telephone"}

    nom = models.CharField(_("nom"), max_length=200)
    email = models.EmailField(_("email"), blank=True)
    telephone = models.CharField(_("téléphone"), max_length=30, blank=True)
    competences = models.ManyToManyField(Fonction, blank=True, verbose_name=_("fonctions"), related_name="exterieurs")
    peut_reserver_orgue = models.BooleanField(
        _("peut réserver un orgue"), default=False, help_text=_("Par son lien personnel, sans compte. Voir la rubrique Orgues des réglages.")
    )

    class Meta:
        verbose_name = _("extérieur")
        ordering = ["nom", "pk"]
        default_permissions = ()
        permissions = [("gerer_exterieurs", N("Gérer les extérieurs et leurs coordonnées"))]

    @classmethod
    def presents(cls):
        """Sans les fiches anonymisées (`socle.depart`), gardées pour l'historique seulement."""
        # shortcut: reconnues à leur nom, sans coordonnées ; un champ dédié si ce nom ou ses traductions changent.
        return cls.objects.exclude(nom__in=traductions("Ancien membre"), email="", telephone="")

    @property
    def fond(self):
        """Même palette que les comptes, en beaucoup plus pâle : 30 % de couleur, 70 % de blanc."""
        canaux = [int(self.couleur[i : i + 2], 16) for i in (1, 3, 5)]
        return "#" + "".join(f"{round(c * 0.3 + 255 * 0.7):02x}" for c in canaux)

    def __str__(self):
        return self.nom

    def clean(self):
        """Un e-mail renseigné ne sert qu'à une personne : ni autre extérieur, ni compte (la casse ne compte pas)."""
        super().clean()
        if self.email and (
            Exterieur.objects.exclude(pk=self.pk).filter(email__iexact=self.email).exists()
            or Utilisateur.objects.filter(email__iexact=self.email).exists()
        ):
            raise ValidationError({"email": _("Cet e-mail est déjà utilisé par un compte ou un extérieur.")})


class PosteQuerySet(models.QuerySet):
    def vacants(self):
        return self.filter(personne=None, exterieur=None)


def prepare_programmes(utilisateur):
    """Compose les programmes par son droit, ou ceux de ses offices par sa fonction."""
    if not utilisateur.is_authenticated:
        return False
    return utilisateur.has_perm("repertoire.composer_programmes") or Poste.objects.filter(personne=utilisateur, fonction__compose=True).exists()


class Poste(models.Model):
    """Une personne attendue à un office : un utilisateur, un extérieur, ou encore personne."""

    journal_detail = True

    office = models.ForeignKey(Office, models.CASCADE)
    fonction = models.ForeignKey(Fonction, models.PROTECT)
    personne = models.ForeignKey(Utilisateur, models.PROTECT, null=True)
    exterieur = models.ForeignKey(Exterieur, models.PROTECT, null=True)
    confirme = models.BooleanField(default=False)

    objects = PosteQuerySet.as_manager()

    class Meta:
        verbose_name = _("poste")
        ordering = ["fonction", "pk"]
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(personne=None) | models.Q(exterieur=None), name="poste_une_seule_personne"
            )
        ]
        permissions = [
            ("affecter", N("Affecter des personnes aux offices")),
            ("se_proposer", N("Se proposer pour un office")),
        ]

    @property
    def est_passe(self):
        return self.office.est_passe

    def __str__(self):
        return f"{self.fonction}, {self.office.resume()}"

    @property
    def titulaire(self):
        return self.personne or self.exterieur

    def candidatures(self):
        return Candidature.objects.filter(office=self.office_id, fonction=self.fonction_id)

    def affecter(self, titulaire):
        if motif := motif_blocage(titulaire):  # dernier garde-fou : les vues contrôlent avant, pour répondre proprement
            raise ValidationError(motif)
        self.personne = titulaire if isinstance(titulaire, Utilisateur) else None
        self.exterieur = titulaire if isinstance(titulaire, Exterieur) else None
        volontaire = bool(self.personne and self.candidatures().filter(personne=self.personne).delete()[0])
        if self.exterieur:
            self.candidatures().filter(exterieur=self.exterieur).delete()
        # Un extérieur n'a pas de compte : le responsable a vu avec lui.
        self.confirme = bool(
            self.exterieur
            or self.personne
            and (volontaire or Instance.objects.get().mode_affectation == Instance.Mode.OFFICE)
        )
        self.save()


class Candidature(models.Model):
    """Volontaire pour une fonction à un office, en attente du choix d'un responsable."""

    journal_detail = True

    office = models.ForeignKey(Office, models.CASCADE)
    fonction = models.ForeignKey(Fonction, models.CASCADE)
    personne = models.ForeignKey(Utilisateur, models.CASCADE, null=True, blank=True)
    exterieur = models.ForeignKey(Exterieur, models.CASCADE, null=True, blank=True)

    class Meta:
        verbose_name = _("candidature")
        ordering = ["pk"]
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=["office", "fonction", "personne"], name="candidature_unique"),
            models.UniqueConstraint(fields=["office", "fonction", "exterieur"], name="candidature_exterieur_unique"),
            models.CheckConstraint(
                condition=models.Q(personne__isnull=False) ^ models.Q(exterieur__isnull=False), name="candidature_un_candidat"
            ),
        ]

    @property
    def titulaire(self):
        return self.personne or self.exterieur

    def __str__(self):
        return f"{self.titulaire} ({self.fonction}), {self.office.resume()}"


class Habitude(models.Model):
    """« Tous les mardis à la messe de 10 h, c'est Paul », quelle que soit la série de l'office (voir `habitudes`)."""

    personne = models.ForeignKey(Utilisateur, models.CASCADE, null=True, editable=False)
    exterieur = models.ForeignKey(Exterieur, models.CASCADE, null=True, editable=False)
    fonction = models.ForeignKey(Fonction, models.CASCADE, verbose_name=_("fonction"))
    type = models.ForeignKey(TypeOffice, models.CASCADE, verbose_name=_("type d'office"))
    jour = models.PositiveSmallIntegerField(_("jour"), choices=WEEKDAYS.items())  # 0 : lundi
    heure = models.TimeField(_("heure"))  # locale
    debut = models.DateField(_("à partir du"))
    fin = models.DateField(_("jusqu'au"), null=True, blank=True)

    class Meta:
        verbose_name = _("habitude")
        ordering = ["jour", "heure", "pk"]
        default_permissions = ()
        constraints = [
            models.CheckConstraint(condition=models.Q(personne__isnull=False) ^ models.Q(exterieur__isnull=False), name="habitude_une_personne")
        ]

    @property
    def titulaire(self):
        return self.personne or self.exterieur

    @property
    def quand(self):
        return _("Tous les %(jour)ss à %(heure)s") % {"jour": str(self.get_jour_display()).lower(), "heure": f"{self.heure:%H:%M}"}

    def __str__(self):
        return f"{self.titulaire} ({self.fonction}), {self.type} : {self.quand}"

    def clean(self):
        super().clean()
        if self.debut and self.fin and self.fin < self.debut:
            raise ValidationError({"fin": _("Cette date doit suivre la première.")})
        if self.debut and self.doublon():
            raise ValidationError(_("Cette habitude existe déjà."))

    def doublon(self):
        """Une autre habitude dit-elle déjà la même chose, sur une période au moins aussi longue ?"""
        memes = Habitude.objects.exclude(pk=self.pk).filter(
            personne=self.personne_id, exterieur=self.exterieur_id, fonction=self.fonction_id, type=self.type_id, jour=self.jour, heure=self.heure
        )
        sans_fin = models.Q(fin=None)
        return memes.filter(sans_fin | models.Q(fin__gte=self.fin) if self.fin else sans_fin, debut__lte=self.debut).exists()

    def reporter(self, **champs):
        """Passe à une autre fonction ou à un autre type ; disparaît si une autre dit déjà la même chose."""
        for nom, valeur in champs.items():
            setattr(self, nom, valeur)
        self.delete() if self.doublon() else self.save()

    def offices(self, parmi):
        """Ceux de ce queryset qu'elle concerne : à venir, non annulés, du bon type, à ce jour et à cette heure."""
        periode = {"debut__date__gte": self.debut} | ({"debut__date__lte": self.fin} if self.fin else {})
        return parmi.filter(
            type=self.type_id, annule=False, fin__gt=timezone.now(), debut__iso_week_day=self.jour + 1, debut__time=self.heure, **periode
        )


class AvisEnAttente(models.Model):
    """Changement fait sur l'écran des rôles et pas encore annoncé : ce que la personne croit tenir à cet office."""

    journal_sans = True  # l'affectation elle-même est inscrite

    office = models.ForeignKey(Office, models.CASCADE)
    personne = models.ForeignKey(Utilisateur, models.CASCADE)
    fonctions = models.JSONField(default=list)  # clés triées des fonctions tenues au dernier avis ; vide : aucune

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=["office", "personne"], name="avis_en_attente_unique")]


class AbsenceQuerySet(models.QuerySet):
    def pendant(self, office):
        """Absences demandées ou validées qui touchent cet office."""
        return self.exclude(etat=Absence.Etat.REFUSEE).filter(debut__lt=office.fin, fin__gt=office.debut)


class Absence(models.Model):
    journal_secrets = {"motif"}

    class Etat(models.TextChoices):
        DEMANDEE = "demandee", _("En attente")
        VALIDEE = "validee", _("Validée")
        REFUSEE = "refusee", _("Refusée")

    personne = models.ForeignKey(Utilisateur, models.CASCADE)
    debut = models.DateTimeField()
    fin = models.DateTimeField()
    motif = models.CharField(
        _("motif"), max_length=300, blank=True, help_text=_("Facultatif. Ne donnez aucun détail personnel. Seuls ceux qui valident les absences le voient.")
    )
    etat = models.CharField(max_length=10, choices=Etat.choices, default=Etat.DEMANDEE)

    objects = AbsenceQuerySet.as_manager()

    class Meta:
        verbose_name = _("absence")
        ordering = ["debut", "pk"]
        default_permissions = ()
        permissions = [
            ("voir_absences", N("Voir les absences de tous")),
            ("valider_absences", N("Valider ou refuser les absences")),
        ]

    @property
    def est_passe(self):
        return self.fin <= timezone.now()

    def __str__(self):
        debut, fin = timezone.localtime(self.debut), timezone.localtime(self.fin)
        if debut.time() == fin.time() == time.min:  # journées entières : la fin est le lendemain à minuit
            fin -= timedelta(days=1)
            if debut.date() == fin.date():
                return _("le %s") % date_format(debut, "j F Y")
            return _("du %(debut)s au %(fin)s") % {"debut": date_format(debut, "j F Y"), "fin": date_format(fin, "j F Y")}
        textes = {"debut": date_format(debut, "j F Y, H:i"), "fin": date_format(fin, "j F Y, H:i")}
        return _("du %(debut)s au %(fin)s") % textes

    def postes(self):
        """Postes à venir que cette absence empêche de tenir."""
        return Poste.objects.filter(
            personne=self.personne_id,
            office__annule=False,
            office__debut__lt=self.fin,
            office__fin__gt=max(self.debut, timezone.now()),
        ).select_related("office__type", "fonction")


class Celebration(models.Model):
    """Solennité, fête ou mémoire. L'instance modifie librement ce qu'elle a importé ou ajouté."""

    class Rang(models.TextChoices):
        SOLENNITE = "solennite", _("Solennité")
        DEFUNTS = "defunts", _("Commémoration des défunts")
        FETE_SEIGNEUR = "fete_seigneur", _("Fête du Seigneur (remplace un dimanche ordinaire)")
        FETE = "fete", _("Fête")
        MEMOIRE = "memoire", _("Mémoire")
        FACULTATIVE = "facultative", _("Mémoire facultative")

    class Couleur(models.TextChoices):
        BLANC = "blanc", _("blanc")
        ROUGE = "rouge", _("rouge")
        VERT = "vert", _("vert")
        VIOLET = "violet", _("violet")
        ROSE = "rose", _("rose")
        NOIR = "noir", _("noir")

    class Regle(models.TextChoices):
        FIXE = "fixe", _("Le même jour chaque année")
        FIXE_APRES = "fixe_apres", _("Le même jour, mais après l'octave de Pâques si la Semaine sainte l'empêche")
        DIMANCHE = "dimanche", _("Le premier dimanche à partir de cette date")
        PAQUES = "paques", _("Selon Pâques")
        BAPTEME = "bapteme", _("Baptême du Seigneur : dimanche après l'Épiphanie")
        FAMILLE = "famille", _("Sainte Famille : dimanche après Noël")

    nom = models.CharField(_("nom"), max_length=200)
    rang = models.CharField(_("rang"), max_length=20, choices=Rang.choices, default=Rang.FACULTATIVE)
    couleur = models.CharField(_("couleur"), max_length=10, choices=Couleur.choices, default=Couleur.BLANC)
    regle = models.CharField(_("date"), max_length=20, choices=Regle.choices, default=Regle.FIXE)
    jour = models.PositiveSmallIntegerField(
        _("jour"), null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)]
    )
    mois = models.PositiveSmallIntegerField(_("mois"), null=True, blank=True, choices=MONTHS.items())
    decalage = models.SmallIntegerField(
        _("jours après Pâques"),
        null=True,
        blank=True,
        validators=[MinValueValidator(-60), MaxValueValidator(240)],  # reste dans l'année civile
        help_text=_("Seulement pour une date selon Pâques. Négatif : avant. Ex. : 39 pour le jeudi de l'Ascension."),
    )
    cle = models.CharField(max_length=200, unique=True, null=True, editable=False)  # vide si ajoutée par l'instance

    class Meta:
        verbose_name = _("célébration")
        ordering = ["nom"]
        default_permissions = ()
        permissions = [("gerer_calendrier", N("Gérer le calendrier liturgique"))]

    def __str__(self):
        return self.nom

    def get_rang_court(self):
        return self.get_rang_display().split(" (")[0]

    def clean(self):
        avec_date = self.regle in (self.Regle.FIXE, self.Regle.FIXE_APRES, self.Regle.DIMANCHE)
        if not avec_date:
            self.jour = self.mois = None
        elif self.jour and self.mois:
            try:
                date(2024, self.mois, self.jour)  # année bissextile : le 29 février est permis
            except ValueError:
                raise ValidationError({"jour": _("Ce jour n'existe pas dans ce mois.")})
        else:
            raise ValidationError({"jour": _("Indiquez le jour et le mois.")})
        if self.regle != self.Regle.PAQUES:
            self.decalage = None
        elif self.decalage is None:
            raise ValidationError({"decalage": _("Indiquez le nombre de jours.")})


class JourAelf(models.Model):
    """Ce qu'AELF indique pour une date : célébration, rang et couleur, jamais un texte (voir `calendrier_aelf`)."""

    journal_sans = True

    class Etat(models.TextChoices):
        ATTENTE = "attente", _("à vérifier")
        ECARTE = "ecarte", _("ignoré")
        APPLIQUE = "applique", _("appliqué")
        GARDE = "garde", _("gardé à la main")  # différence jamais acceptée, masquée par un changement de l'instance

    date = models.DateField()
    etat = models.CharField(max_length=10, choices=Etat.choices)
    zone = models.CharField(max_length=10)
    nom = models.CharField(max_length=200, blank=True)  # vide : jour sans fête, nommé par le calcul
    rang = models.CharField(max_length=20, choices=Celebration.Rang.choices, blank=True)
    couleur = models.CharField(max_length=10, choices=Celebration.Couleur.choices)
    # La célébration reconnue. `cle` survit à sa suppression : on sait alors qu'elle a été retirée à la main.
    celebration = models.ForeignKey(Celebration, models.SET_NULL, null=True)
    cle = models.CharField(max_length=200, blank=True)
    lu_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["date", "etat"], name="un_jour_aelf_par_etat")]
        default_permissions = ()


class ImportAelf(models.Model):
    """Suivi de la lecture du calendrier d'AELF : une seule ligne."""

    journal_sans = True

    debut = models.DateField(null=True)  # période demandée, vide une fois lue
    fin = models.DateField(null=True)
    demande_le = models.DateTimeField(null=True)
    battement = models.DateTimeField(null=True)  # dernier signe de la lecture en cours
    erreur_le = models.DateTimeField(null=True)
    auto_le = models.DateField(null=True)  # dernier passage automatique terminé
    absents = models.PositiveSmallIntegerField(default=0)  # jours de la dernière période demandée sans réponse utile
    base_vue = models.CharField(max_length=64, blank=True)  # empreinte du calendrier de base déjà importé ou ignoré

    class Meta:
        default_permissions = ()

    @classmethod
    def charger(cls):
        return cls.objects.get_or_create(pk=1)[0]


class Lien(models.Model):
    """Accès sans mot de passe (voir `acces`)."""

    journal_sans = True  # porte un jeton ; ses gestes sont inscrits par les vues

    class Nature(models.TextChoices):
        EXTERIEUR = "exterieur", _("Offices d'un extérieur")
        PERSONNEL = "personnel", _("Mes offices")
        COMPLET = "complet", _("Tout le planning publié")

    nature = models.CharField(max_length=10, choices=Nature.choices)
    empreinte = models.CharField(max_length=64, unique=True)
    personne = models.ForeignKey(Utilisateur, models.CASCADE, null=True)
    exterieur = models.ForeignKey(Exterieur, models.CASCADE, null=True)
    cree = models.DateTimeField()
    expire = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=["nature", "personne", "exterieur"], name="lien_unique", nulls_distinct=False
            )
        ]

    @property
    def expire_passe(self):
        return self.expire is not None and self.expire <= timezone.now()


def chemin_autorisation(_objet, nom):
    return f"autorisations/{get_random_string(32)}{Path(nom).suffix.lower()}"


class Autorisation(models.Model):
    """Accord signé des responsables légaux d'un mineur. Document sensible : jamais servi publiquement, chaque ouverture est journalisée."""

    journal_secrets = {"fichier", "responsable", "contact"}

    personne = models.OneToOneField(Utilisateur, models.CASCADE, null=True, blank=True)
    exterieur = models.OneToOneField(Exterieur, models.CASCADE, null=True, blank=True)
    fichier = models.FileField(upload_to=chemin_autorisation, blank=True)  # vidé au retrait de l'accord
    responsable = models.CharField(_("nom du responsable légal"), max_length=200)
    contact = models.CharField(_("contact du responsable légal"), max_length=300)
    signee_le = models.DateField(_("date de la signature"))
    retiree_le = models.DateField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = _("autorisation de mineur")
        default_permissions = ()
        permissions = [
            ("voir_autorisation_mineur", N("Ouvrir l'autorisation signée d'un mineur")),
            ("gerer_autorisation_mineur", N("Déposer ou retirer l'autorisation d'un mineur")),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(personne__isnull=False) ^ models.Q(exterieur__isnull=False), name="autorisation_une_personne"
            )
        ]

    def __str__(self):  # aucun nom : le journal le reprend
        return f"autorisation n°{self.pk}"

    @property
    def titulaire(self):
        return self.personne or self.exterieur


def effacer_document(stockage, nom):
    """Une fois la transaction réussie : annulée, la base pointerait un document disparu."""
    if nom:
        transaction.on_commit(lambda: stockage.delete(nom))


@receiver(post_delete, sender=Autorisation)
def effacer_fichier(sender, instance, **kwargs):
    effacer_document(instance.fichier.storage, instance.fichier.name)


def motif_blocage(titulaire):
    """Seul point de contrôle : pourquoi ce mineur ne peut être planifié, ou None. Ne montre jamais le document."""
    if not isinstance(titulaire, (Utilisateur, Exterieur)) or not titulaire.mineur_actuel:
        return None
    champ = "personne" if isinstance(titulaire, Utilisateur) else "exterieur"
    return motif_accord(Autorisation.objects.filter(**{champ: titulaire}).first())  # relue : c'est le dernier garde-fou


def motif_accord(a):
    if not a:
        return str(_("mineur : autorisation des responsables manquante"))
    if a.retiree_le:
        return str(_("mineur : autorisation retirée"))


def sans_accord():
    """{personne: motif} des mineurs dont l'autorisation manque ou est retirée."""
    manques = {}
    for modele in (Utilisateur, Exterieur):
        for p in modele.objects.filter(mineur=True).select_related("autorisation"):
            if p.mineur_actuel and (motif := motif_accord(getattr(p, "autorisation", None))):
                manques[p] = motif
    return manques
