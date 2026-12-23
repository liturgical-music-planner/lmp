from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils.crypto import get_random_string, salted_hmac
from django.utils.formats import date_format
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop as N

from planning.models import Exterieur, motif_blocage
from socle.models import Lieu, Ordonnee, Utilisateur


class Orgue(models.Model):
    journal_secrets = {"jeton_public"}

    nom = models.CharField(_("nom"), max_length=100, help_text=_("Ex. : Grand orgue, Orgue de chœur."))
    lieu = models.ForeignKey(
        Lieu, models.PROTECT, verbose_name=_("lieu"), help_text=_("Tout office célébré dans ce lieu occupe l'orgue.")
    )
    facteur = models.CharField(_("facteur"), max_length=200, blank=True)
    contact = models.CharField(_("coordonnées du facteur"), max_length=300, blank=True)
    inventaire = models.CharField(
        _("fiche de l'Inventaire des orgues"),
        max_length=300,
        blank=True,
        validators=[
            RegexValidator(
                r"^https?://(www\.)?inventaire-des-orgues\.fr/detail/[\w-]+/?([?#]\S*)?\Z",
                _("Copiez l'adresse complète de la fiche : https://inventaire-des-orgues.fr/detail/…"),
            )
        ],
        help_text=_("Facultatif. Cherchez l'orgue sur inventaire-des-orgues.fr, ouvrez sa fiche et copiez son adresse ici."),
    )
    composition = models.TextField(_("composition"), blank=True, help_text=_("Un clavier par paragraphe : son nom, puis un jeu par ligne."))
    caracteristiques = models.TextField(_("caractéristiques"), blank=True, help_text=_("Emplacement, état, transmission, buffet…"))
    historique = models.TextField(_("historique"), blank=True, help_text=_("Construction et grands travaux."))
    consignes = models.TextField(
        _("consignes"),
        blank=True,
        help_text=_("Clé, mise en route… Visibles par toute personne qui a un créneau, et jointes aux e-mails d'acceptation et de modification : elles partent donc à des personnes extérieures."),
    )
    note = models.TextField(_("note"), blank=True, help_text=_("Visible par la gestion des orgues seulement."))
    archive = models.BooleanField(default=False, editable=False)
    # Adresse de la page publique de signalement, affichée sur l'affiche de la tribune : gardée en clair pour pouvoir la réimprimer.
    jeton_public = models.CharField(max_length=40, blank=True, editable=False)
    importe_le = models.DateField(null=True, editable=False)

    class Meta:
        verbose_name = _("orgue")
        ordering = ["lieu", "nom"]
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=["lieu", "nom"], name="orgue_unique"),
            models.UniqueConstraint(fields=["jeton_public"], condition=~models.Q(jeton_public=""), name="orgue_jeton_unique"),
        ]
        permissions = [("voir_orgues", N("Voir les orgues et leur occupation")), ("gerer_orgues", N("Gérer les orgues"))]

    def __str__(self):
        return f"{self.nom} ({self.lieu})"

    @property
    def rempli(self):
        """Un import remplacerait quelque chose."""
        return bool(self.composition or self.caracteristiques or self.historique)


def proteger(collector, field, liste, using):
    """Une réservation interdit de supprimer son orgue ou son titulaire ; une demande refusée, gardée pour l'historique, part avec eux."""
    regle = models.PROTECT if any(not r.refusee for r in liste) else models.CASCADE
    regle(collector, field, liste, using)


class Usage(Ordonnee):
    """Utilisation proposée dans le formulaire public ; « Autre » s'y ajoute toujours."""

    nom = models.CharField(_("nom"), max_length=100, unique=True)

    class Meta:
        verbose_name = _("utilisation")
        ordering = ["ordre"]
        default_permissions = ()

    def __str__(self):
        return self.nom


EFFACE = N("(effacé)")  # remplace un nom effacé ; marque aussi ce qui est déjà fait : l'effacement reste idempotent


def empreinte_email(email):
    """Relie les demandes d'une même adresse une fois celle-ci effacée, sans permettre de la retrouver sans la clé secrète."""
    return salted_hmac("orgues.demandeur", email.strip().lower(), algorithm="sha256").hexdigest()


class Reservation(models.Model):
    """Créneau demandé ou accepté. Annulé, il disparaît ; refusé, il reste (motif dans `suivi`), avec les demandes traitées. Les offices n'en ont pas : voir `occupation`."""

    journal_secrets = {"contact", "email", "groupe", "motif", "note", "suivi"}
    journal_ignores = {"empreinte"}

    class Nature(models.TextChoices):
        TRAVAIL = "travail", _("Travail ou répétition")
        ENTRETIEN = "entretien", _("Entretien")
        AUTRE = "autre", _("Autre")

    orgue = models.ForeignKey(Orgue, proteger, verbose_name=_("orgue"))
    debut = models.DateTimeField(db_index=True)
    fin = models.DateTimeField()
    nature = models.CharField(_("pour"), max_length=15, choices=Nature.choices, default=Nature.TRAVAIL)
    motif = models.CharField(_("précision"), max_length=200, blank=True, help_text=_("Pour « Autre »."))
    # Au plus un des trois ; `clean` du formulaire y veille.
    personne = models.ForeignKey(Utilisateur, proteger, null=True, blank=True, verbose_name=_("utilisateur"))
    exterieur = models.ForeignKey(Exterieur, proteger, null=True, blank=True, verbose_name=_("extérieur"))
    groupe = models.CharField(_("autre personne ou groupe"), max_length=200, blank=True)
    contact = models.CharField(
        _("contact"), max_length=300, blank=True, help_text=_("Visible par la gestion des orgues seulement.")
    )
    email = models.EmailField(_("e-mail"), blank=True, help_text=_("Visible par la gestion des orgues seulement."))
    empreinte = models.CharField(max_length=64, blank=True, editable=False)  # de l'e-mail, voir `de_passage` ; effacée avec le nom
    note = models.CharField(
        _("note"), max_length=300, blank=True, help_text=_("Visible par la personne qui a réservé et par la gestion des orgues.")
    )
    acceptee = models.BooleanField(default=False)
    refusee = models.BooleanField(_("refusée"), default=False, editable=False)  # le motif est dans `suivi`
    publique = models.BooleanField(default=False, editable=False)  # venue du formulaire public
    langue = models.CharField(max_length=5, blank=True, editable=False)  # celle du demandeur sur ce formulaire, pour lui répondre ; vide : celle de l'instance
    accord_le = models.DateTimeField(null=True, editable=False)  # accord donné sur le formulaire public
    entretien = models.ForeignKey("Entretien", models.CASCADE, null=True, editable=False)  # créneau bloqué pour un entretien
    traitee_le = models.DateTimeField(null=True, editable=False)  # accord ou refus de la gestion
    # Remplis après coup : un créneau passé ne se supprime plus.
    annulee = models.BooleanField(
        _("n'a pas eu lieu"), default=False, help_text=_("Le créneau reste affiché, barré.")
    )
    suivi = models.CharField(
        _("note après coup"),
        max_length=300,
        blank=True,
        help_text=_("Ex. : n'est pas venu. Visible par la personne qui a réservé et par la gestion des orgues."),
    )

    class Meta:
        verbose_name = _("réservation d'orgue")
        ordering = ["debut", "pk"]
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=models.Q(fin__gt=models.F("debut")), name="reservation_fin_apres_debut")]
        permissions = [
            ("reserver_orgue", N("Réserver un orgue")),
            ("voir_reservants", N("Voir qui a réservé un orgue")),
        ]

    @property
    def est_passe(self):
        return self.fin <= now()

    @property
    def creneau(self):
        debut, fin = localtime(self.debut), localtime(self.fin)
        return f"{date_format(debut, 'l j F Y, H:i')} – {date_format(fin, 'H:i')}"

    @property
    def usage(self):
        return self.motif or self.get_nature_display()

    def __str__(self):
        return f"{self.orgue}, {self.creneau}"

    @classmethod
    def de_passages(cls):
        """Demandes du formulaire public et réservations saisies par la gestion pour un nom tapé : mêmes règles d'effacement."""
        return cls.objects.filter(Q(publique=True) | Q(personne=None, exterieur=None, entretien=None))

    @property
    def de_passage(self):
        """Même condition que `de_passages`."""
        return self.publique or not (self.personne_id or self.exterieur_id or self.entretien_id)

    @property
    def effacable(self):
        """Il reste de quoi reconnaître ou joindre le demandeur."""
        return self.de_passage and bool(self.groupe not in ("", EFFACE) or self.email or self.contact or self.empreinte)

    def du_meme_demandeur(self):
        """Celle-ci et celles de la même adresse, ou de son empreinte quand l'adresse est déjà effacée."""
        memes = Q(pk=self.pk)
        if self.email:
            memes |= Q(email__iexact=self.email)
        if self.empreinte:
            memes |= Q(empreinte=self.empreinte)
        return Reservation.de_passages().filter(memes)

    def save(self, *args, **kwargs):
        if not self.de_passage:
            self.empreinte = ""  # passée au nom d'un compte ou d'un extérieur : ses propres règles
        elif self.email:
            self.empreinte = empreinte_email(self.email)
        super().save(*args, **kwargs)

    def oublier_empreinte(self, modifies):
        """Nom ou e-mail corrigé alors qu'il n'y a plus d'e-mail : l'empreinte désignerait encore l'ancien demandeur."""
        if not self.email and {"groupe", "email"} & set(modifies):
            self.empreinte = ""

    @property
    def titulaire(self):
        return self.personne or self.exterieur or (_(EFFACE) if self.groupe == EFFACE else self.groupe)

    def clean(self):
        if self.debut and self.fin and self.fin <= self.debut:
            raise ValidationError(_("La fin doit venir après le début, le même jour."))
        if self.fin and self.fin > now() and (motif := motif_blocage(self.personne or self.exterieur)):
            raise ValidationError(_("%(personne)s : %(motif)s") % {"personne": self.titulaire, "motif": motif})


class Facteur(models.Model):
    """Qui entretient un orgue : une fiche à réutiliser d'un entretien à l'autre."""

    nom = models.CharField(_("nom"), max_length=200, unique=True)
    contact = models.TextField(_("coordonnées"), max_length=500, blank=True)

    class Meta:
        verbose_name = _("facteur")
        ordering = ["nom"]
        default_permissions = ()

    def __str__(self):
        return self.nom


class Entretien(models.Model):
    """Ce qui a été fait ou est prévu sur un orgue (accord, relevage, réparation…) : passé ou prévu selon sa date."""

    orgue = models.ForeignKey(Orgue, models.PROTECT, editable=False)
    date = models.DateField(_("date"), help_text=_("Passée : l'entretien a eu lieu. À venir : il est prévu."))
    date_fin = models.DateField(_("jusqu'au"), null=True, blank=True, help_text=_("Pour un entretien sur plusieurs jours. Sans créneau bloqué, l'orgue reste réservable."))
    objet = models.CharField(_("objet"), max_length=200, help_text=_("Ex. : accord, relevage, réparation."))
    facteur = models.ForeignKey(Facteur, models.PROTECT, null=True, blank=True, verbose_name=_("facteur"))
    texte = models.TextField(_("détail"), blank=True)
    prochaine = models.DateField(
        _("prochaine échéance"), null=True, blank=True, help_text=_("La gestion des orgues est prévenue à son approche.")
    )

    class Meta:
        verbose_name = _("entretien")
        ordering = ["-date", "-pk"]
        default_permissions = ()

    @property
    def est_passe(self):
        return self.date < localdate()

    def __str__(self):
        return f"{self.objet}, {date_format(self.date, 'j F Y')}"


class Signalement(models.Model):
    class Genre(models.TextChoices):
        PROBLEME = "probleme", _("Problème")
        BESOIN = "besoin", _("Besoin")
        REMARQUE = "remarque", _("Remarque")

    class Etat(models.TextChoices):
        OUVERT = "ouvert", _("Ouvert")
        COURS = "cours", _("En cours")
        REGLE = "regle", _("Réglé")

    orgue = models.ForeignKey(Orgue, models.PROTECT, verbose_name=_("orgue"))
    # Vide : envoyé par la page publique de l'orgue. `nom` et `reservation` sont alors déclarés par l'inconnu, jamais vérifiés.
    auteur = models.ForeignKey(Utilisateur, models.PROTECT, null=True, editable=False)
    nom = models.CharField(_("votre nom (facultatif)"), max_length=100, blank=True)
    reservation = models.ForeignKey(Reservation, models.SET_NULL, null=True, editable=False)
    accord_le = models.DateTimeField(null=True, editable=False)  # accord donné sur le formulaire public
    date = models.DateTimeField(auto_now_add=True)
    regle_le = models.DateTimeField(null=True, editable=False)  # date de règlement : la conservation compte à partir d'elle
    genre = models.CharField(_("genre"), max_length=10, choices=Genre.choices, default=Genre.PROBLEME)
    texte = models.TextField(_("description"), max_length=2000)
    etat = models.CharField(_("état"), max_length=10, choices=Etat.choices, default=Etat.OUVERT)
    notes = models.TextField(_("notes"), max_length=2000, blank=True, help_text=_("Visibles par l'auteur du signalement."))

    precisions = models.JSONField(default=list, editable=False)  # [[titre, texte]], voir `precisions.py`
    archive = models.BooleanField(default=False, editable=False)  # seulement une fois réglé
    # Fusion : le même problème signalé plusieurs fois ; les rattachés gardent leur texte, rien n'est effacé.
    principal = models.ForeignKey("self", models.SET_NULL, null=True, editable=False, related_name="rattaches")

    class Meta:
        verbose_name = _("signalement")
        ordering = ["-date", "-pk"]
        default_permissions = ()
        permissions = [("signaler", N("Signaler un problème ou un besoin sur un orgue"))]

    def __str__(self):
        return f"{self.get_genre_display()}, {self.orgue}"

    def save(self, *args, **kwargs):
        if self.etat != self.Etat.REGLE:  # rouvert, il revient dans la liste
            self.archive = False
            self.regle_le = None
        elif not self.regle_le:
            self.regle_le = now()
        super().save(*args, **kwargs)

    @classmethod
    def dater_reglement(cls, liste):
        """Même règle que `save`, après un `update` de l'état."""
        liste.exclude(etat=cls.Etat.REGLE).update(regle_le=None)
        liste.filter(etat=cls.Etat.REGLE, regle_le=None).update(regle_le=now())


def chemin_photo(_objet, _nom):
    return f"signalements/{get_random_string(24)}.jpg"


class Photo(models.Model):
    """Photo d'un signalement, réduite et débarrassée de ses informations cachées (lieu, appareil)."""

    journal_sans = True

    signalement = models.ForeignKey(Signalement, models.CASCADE)
    image = models.FileField(upload_to=chemin_photo)

    class Meta:
        ordering = ["pk"]
        default_permissions = ()
