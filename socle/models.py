from collections import Counter
from datetime import timedelta
from unicodedata import combining, normalize

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models.functions import Lower
from django.utils.crypto import salted_hmac
from django.utils.timezone import localdate, now
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop as N
from django.utils.translation import override

from .chiffrement import chiffrer, dechiffrer
from .fuseau import DEFAUT
from .langues import langue_de

# La couleur finit dans l'attribut `style` des pages : rien d'autre que #rrvvbb.
COULEUR = [RegexValidator(r"^#[0-9a-fA-F]{6}\Z", _("Couleur attendue sous la forme #rrvvbb."))]


def texte_sur(couleur):
    """Couleur de texte, sombre ou blanche, la plus lisible sur ce fond (contraste WCAG)."""

    def luminance(c):
        canaux = [int(c[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, v, b = (x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in canaux)
        return 0.2126 * r + 0.7152 * v + 0.0722 * b

    fond = luminance(couleur) + 0.05
    sombre, blanc = "#15201f", "#ffffff"
    return sombre if fond / (luminance(sombre) + 0.05) > 1.05 / fond else blanc


PALETTE = (
    "#98cceb #e5bf6d #dfaef5 #88d9a5 #5edada #bbcf7c #94d3c1 #b1cfa1 #2a3c97 #297613 #943b84 #534537 #386a86 #46b0ff "
    "#6b4cae #5d3270 #a795ff #666736 #005725 #7dbc56 #bea90b #a2a7bb #1762b6 #72577f #2d496d #4dbea4 #aeab77 #d186e2 "
    "#41b9d3 #35705d #01544d #8da4ed"
).split()


class Coloree(models.Model):
    """Personne repérée par une couleur fixe dans le planning. Le rouge est réservé aux postes à pourvoir."""

    couleur = models.CharField(_("couleur dans le planning"), max_length=7, validators=COULEUR)

    class Meta:
        abstract = True

    @classmethod
    def prochaine_couleur(cls):
        """La première couleur de la palette parmi les moins utilisées."""
        prises = Counter(cls.objects.values_list("couleur", flat=True))
        return min(PALETTE, key=lambda c: prises[c])

    def save(self, *args, **kwargs):
        self.couleur = self.couleur or self.prochaine_couleur()
        super().save(*args, **kwargs)

    @property
    def fond(self):
        return self.couleur

    @property
    def style(self):
        return f"--p:{self.fond};--t:{texte_sur(self.fond)}"


def limite(nom, maximum, depart=None):
    """Sans `depart` : exception d'une personne, vide tant que le réglage de l'instance lui convient."""
    if depart is None:
        options = {"null": True, "blank": True, "help_text": _("Vide : comme dans les réglages. 0 : aucune limite.")}
    else:
        options = {"default": depart, "help_text": _("0 : aucune limite.")}
    return models.PositiveSmallIntegerField(nom, validators=[MaxValueValidator(maximum)], **options)


LIMITES = {
    "repos_heures": (_("repos minimal entre deux jours de service, en heures"), 24),
    "services_jour": (_("nombre maximal de services par jour"), 20),
    "services_semaine": (_("nombre maximal de services par semaine"), 50),
    "jours_repos": (_("nombre minimal de jours sans service par semaine"), 6),
}


class Ordonnee(models.Model):
    """Liste rangée à la main, par glisser-déposer (`views.ranger`). Un nouvel élément se place à la fin."""

    ordre = models.PositiveSmallIntegerField(_("ordre d'affichage"), editable=False)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.ordre is None:
            dernier = type(self)._base_manager.using(kwargs.get("using")).aggregate(n=models.Max("ordre"))["n"]
            self.ordre = (dernier or 0) + 1
        super().save(*args, **kwargs)


class Chargee(models.Model):
    """Personne dont la charge est surveillée (`planning.charge`), avec ses exceptions aux réglages de l'instance."""

    repos_heures = limite(*LIMITES["repos_heures"])
    services_jour = limite(*LIMITES["services_jour"])
    services_semaine = limite(*LIMITES["services_semaine"])
    jours_repos = limite(*LIMITES["jours_repos"])

    class Meta:
        abstract = True

    def limites(self, instance):
        siennes = {nom: getattr(self, nom) if instance.charge_exceptions else None for nom in LIMITES}
        return {nom: getattr(instance, nom) if valeur is None else valeur for nom, valeur in siennes.items()}


JOURS = [_("Lundi"), _("Mardi"), _("Mercredi"), _("Jeudi"), _("Vendredi"), _("Samedi"), _("Dimanche")]


class Semaine(models.IntegerChoices):
    """Premier jour affiché, numéroté comme `date.weekday`."""

    LUNDI = 0, _("Lundi")
    DIMANCHE = 6, _("Dimanche")


class Niveau(models.IntegerChoices):
    """Niveaux du journal, comme dans un journal de serveur."""

    DEBUG = 10, "Debug"
    INFO = 20, "Info"
    WARNING = 30, "Warning"
    CRITICAL = 40, "Critical"


def conservation(niveau, jours):
    return models.PositiveSmallIntegerField(niveau.label, default=jours, validators=[MaxValueValidator(3650)])


class Mineure(models.Model):
    """Fiche d'une personne qui peut être mineure : la date de ses 18 ans suffit, pas sa date de naissance (voir `planning.Autorisation`)."""

    mineur = models.BooleanField(_("mineur"), default=False)
    majeur_le = models.DateField(_("date de ses 18 ans"), null=True, blank=True)

    class Meta:
        abstract = True

    @property
    def mineur_actuel(self):
        return self.mineur and (self.majeur_le is None or self.majeur_le > localdate())

    def clean(self):
        super().clean()
        if self.mineur and not self.majeur_le:
            raise ValidationError({"majeur_le": _("Indiquez la date de ses 18 ans.")})


class UtilisateurManager(BaseUserManager):
    def get_by_natural_key(self, email):
        return self.get(email__iexact=email)


class Utilisateur(Coloree, Chargee, Mineure, AbstractBaseUser, PermissionsMixin):
    """Compte identifié par son email.

    Droits propres = `user_permissions`. Modèles de droits = `groups` : gabarits, dont les droits sont copiés
    à l'attribution ; le lien ne sert qu'à savoir d'où viennent les droits (voir `droits.modeles_attribues`).
    """

    journal_secrets = {"password", "telephone", "telephone_pro"}
    journal_ignores = {"last_login", "double_auth_depuis", "jeton_session"}

    email = models.EmailField(_("email"))
    prenom = models.CharField(_("prénom"), max_length=100)
    nom = models.CharField(_("nom"), max_length=100)
    telephone = models.CharField(_("téléphone"), max_length=30, blank=True)
    telephone_pro = models.CharField(_("téléphone professionnel"), max_length=30, blank=True)
    is_active = models.BooleanField(_("actif"), default=True)
    langue = models.CharField(_("langue de l'application"), max_length=5, choices=settings.LANGUAGES, blank=True)  # vide : celle de l'instance
    # Vide seulement avant l'enregistrement : `save` reprend alors le réglage de l'instance.
    debut_semaine = models.PositiveSmallIntegerField(_("début de la semaine"), choices=Semaine.choices)

    sans_notifications = models.JSONField(default=list, editable=False)  # genres décochés dans le profil
    urgentes = models.BooleanField(
        _("recevoir quand même les notifications urgentes"),
        default=True,
        help_text=_("Celles qui demandent une réponse ou changent ce qui était prévu, à moins de 3 jours."),
    )
    salarie = models.BooleanField(_("salarié"), default=False)
    accord_donnees_le = models.DateTimeField(null=True, editable=False)  # accord sur l'utilisation des données ; vide : non donné ou retiré
    cree_le = models.DateField(_("compte créé le"), auto_now_add=True, null=True)
    double_auth_depuis = models.DateTimeField(null=True, editable=False)  # début du délai quand la double authentification est exigée
    jeton_session = models.CharField(max_length=32, blank=True, editable=False)  # change : les autres sessions se ferment

    objects = UtilisateurManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"

    class Meta:
        verbose_name = _("compte")
        ordering = ["nom", "prenom"]
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="email_unique",
                violation_error_message=_("Un compte existe déjà avec cet email."),
            )
        ]
        default_permissions = ()
        permissions = [
            ("voir_utilisateurs", N("Voir les utilisateurs")),
            ("voir_annuaire", N("Voir l'annuaire des contacts")),
            ("creer_utilisateur", N("Créer un utilisateur")),
            ("modifier_utilisateur", N("Modifier un utilisateur")),
            ("desactiver_utilisateur", N("Désactiver ou réactiver un utilisateur")),
            ("generer_lien", N("Générer un lien d'accès")),
            ("attribuer_droits", N("Attribuer des droits")),
            ("gerer_modeles", N("Gérer les modèles de droits")),
            ("exporter_donnees", N("Exporter les données d'une personne")),
            ("effacer_donnees_personne", N("Effacer les données d'une personne")),
        ]

    def __str__(self):
        return f"{self.prenom} {self.nom}"

    def _get_session_auth_hash(self, secret=None):
        empreinte = super()._get_session_auth_hash(secret)
        if not self.jeton_session:  # même empreinte qu'avant : personne n'est déconnecté
            return empreinte
        return salted_hmac("socle.jeton_session", empreinte + self.jeton_session, secret=secret, algorithm="sha256").hexdigest()

    def save(self, *args, **kwargs):
        if self.debut_semaine is None:
            self.debut_semaine = Instance.objects.get().debut_semaine
        super().save(*args, **kwargs)


class SecondFacteur(models.Model):
    """Second facteur d'un compte. Jamais au journal : il contient des secrets (voir `socle.double_auth`)."""

    journal_sans = True

    class Moyen(models.TextChoices):
        EMAIL = "email", _("Un code envoyé par e-mail")
        APPLICATION = "application", _("Une application génératrice de codes")

    utilisateur = models.OneToOneField(Utilisateur, models.CASCADE, related_name="second_facteur")
    email = models.BooleanField(default=False)  # un code envoyé à l'adresse du compte
    secret = models.TextField(blank=True)  # TOTP, chiffré (socle.chiffrement) ; non vide : l'application est un moyen actif
    dernier_pas = models.BigIntegerField(default=0)  # dernier pas TOTP accepté : un code ne sert qu'une fois
    secours = models.JSONField(default=list)  # empreintes des codes de secours non utilisés
    jeton = models.CharField(max_length=32)  # change avec le facteur : annule les appareils mémorisés
    email_depuis = models.DateTimeField(null=True, blank=True)  # vide : moyen activé avant l'enregistrement des dates
    application_depuis = models.DateTimeField(null=True, blank=True)
    application_nom = models.CharField(max_length=40, blank=True)  # facultatif, ex. « Téléphone perso »

    @property
    def application(self):
        return bool(self.secret)

    class Meta:
        default_permissions = ()  # pas de droits à attribuer : le catalogue ne propose que les droits utiles


def delai(nom, jours):
    return models.PositiveSmallIntegerField(
        nom, default=jours, validators=[MaxValueValidator(365)], help_text=_("En jours avant l'office. 0 : jamais.")
    )


class Instance(models.Model):
    """Réglages de l'organisation : une seule ligne, créée à l'installation."""

    journal_important = True

    class Mode(models.TextChoices):
        OFFICE = "office", _("Affecté d'office")
        CONFIRMER = "confirmer", _("Affecté, puis confirmé par la personne")
        VOLONTARIAT = "volontariat", _("Volontariat : chacun se propose, un responsable choisit")

    class Conflits(models.TextChoices):
        PRIORITE = "priorite", _("Office prioritaire")
        BLOQUER = "bloquer", _("Toujours bloquer")
        AVERTIR = "avertir", _("Seulement avertir")

    class Entete(models.TextChoices):
        DEUX = "deux", _("Logo et nom")
        LOGO = "logo", _("Logo seul")
        NOM = "nom", _("Nom seul")

    class Tri(models.TextChoices):
        NOM = "nom", _("Par nom")
        PRENOM = "prenom", _("Par prénom")

    class ZoneAelf(models.TextChoices):
        """Zones de l'API d'AELF (voir `planning.aelf`)."""

        FRANCE = "france", _("France")
        BELGIQUE = "belgique", _("Belgique")
        SUISSE = "suisse", _("Suisse")
        LUXEMBOURG = "luxembourg", _("Luxembourg")
        CANADA = "canada", _("Canada")
        AFRIQUE = "afrique", _("Afrique")
        ROMAIN = "romain", _("Calendrier romain général")

    service = models.CharField(
        _("nom / service"), max_length=100, blank=True, help_text=_("Affiché au-dessus du nom de l'organisation. Vide : rien.")
    )
    nom = models.CharField(_("nom de l'organisation"), max_length=200, default="LMP")
    langue = models.CharField(
        _("langue de l'application"), max_length=5, choices=settings.LANGUAGES, default="fr",
        help_text=_("Chacun peut en choisir une autre dans son profil. Ce qui est déjà créé (moments, fonctions, types d'office…) garde son nom."),
    )
    fuseau = models.CharField(
        _("fuseau horaire"), max_length=64, default=DEFAUT,
        help_text=_("Heures affichées et envoyées par e-mail. Après un changement, les offices déjà saisis s'affichent décalés."),
    )
    langues_offices = models.BooleanField(
        _("offices en plusieurs langues"),
        default=False,
        help_text=_("Coché : les langues se choisissent pour chaque office et chaque type d'office. Décoché : elles ne sont ni demandées ni affichées ; celles déjà notées sont gardées. Sans effet sur le répertoire."),
    )
    langue_unique = models.CharField(  # code de planning.models.LANGUES
        _("langue des offices"), max_length=10, default="FR",
        help_text=_("Donnée à chaque nouvel office quand la case ci-dessus est décochée."),
    )
    chante_recemment_semaines = models.PositiveSmallIntegerField(
        _("« chanté récemment » : depuis moins de (semaines)"), default=8,
        validators=[MinValueValidator(1), MaxValueValidator(104)],
        help_text=_("À la composition d'un programme, un chant chanté dans les semaines qui précèdent l'office descend dans la liste."),
    )
    bien_connu_fois = models.PositiveSmallIntegerField(
        _("« bien connu » : à partir de (fois chanté)"), default=5,
        validators=[MinValueValidator(1), MaxValueValidator(1000)],
        help_text=_("À la composition d'un programme, un chant bien connu remonte dans la liste."),
    )
    zone_aelf = models.CharField(
        _("zone du calendrier AELF"), max_length=10, choices=ZoneAelf.choices, default=ZoneAelf.FRANCE,
        help_text=_("Pays dont AELF suit le calendrier, pour les lectures des offices et le calendrier liturgique."),
    )
    aelf_auto = models.BooleanField(
        _("comparer chaque jour le calendrier liturgique avec AELF"),
        default=True,
        help_text=_("L'application lit les jours qu'AELF vient de publier. Une différence attend votre accord : rien ne change sans vous."),
    )
    verifier_version = models.BooleanField(
        _("chercher chaque jour si une nouvelle version est publiée"),
        default=True,
        help_text=_("L'application lit la liste publique des versions sur GitHub, sans rien envoyer de vos données. Elle ne se met jamais à jour seule."),
    )
    canal_versions = models.CharField(  # vide : celui de la version installée (versions.canal)
        _("versions annoncées"), max_length=10, blank=True,
        choices=[("stable", _("Stable")), ("beta", _("Bêta (non stable)")), ("alpha", _("Alpha (non stable)"))],
        help_text=_("Change seulement les versions annoncées et les commandes à copier dans la vue d'ensemble : rien ne s'installe seul. Bêta et alpha servent aux essais ; bêta annonce aussi les versions stables, alpha les annonce toutes."),
    )
    double_auth = models.CharField(
        _("double authentification obligatoire pour"),
        max_length=15,
        choices=[("personne", _("Personne")), ("administrateurs", _("Les administrateurs")), ("tous", _("Tous les comptes"))],
        default="personne",
        help_text=_("Les personnes concernées ont 14 jours pour l'activer, puis elle devient exigée. Un administrateur doit avoir l'application (l'e-mail peut s'y ajouter) ; les autres, l'un ou l'autre moyen. Les extérieurs ne sont pas concernés."),
    )
    # Fonctionnalités expérimentales (`assistants`) : lire `mcp_actif`, jamais `mcp` seul.
    mcp = models.BooleanField(
        _("activer le connecteur pour assistants (MCP)"),
        default=False,
        help_text=_("Un administrateur peut alors autoriser un assistant (ChatGPT, Claude…) à consulter l'application avec ses propres droits, après s'être connecté ici, et le retirer depuis son profil. Éteint : les accès déjà donnés cessent de fonctionner."),
    )
    mcp_ecriture = models.BooleanField(
        _("autoriser l'écriture par les assistants"),
        default=False,
        help_text=_("Un assistant peut alors aussi créer, modifier et supprimer, dans la limite des droits du compte. Chaque écriture est inscrite au journal."),
    )
    mode_affectation = models.CharField(
        _("mode d'affectation"), max_length=20, choices=Mode.choices, default=Mode.OFFICE
    )
    delai_vacants = delai(_("postes à pourvoir"), 7)
    delai_brouillons = delai(_("offices encore en brouillon"), 14)
    delai_reponses = delai(_("réponses attendues"), 3)
    rappels = models.BooleanField(
        _("envoyer aussi une notification"),
        default=True,
        help_text=_("Une seule fois par office, quand son délai est atteint. Sinon, l'accueil seul le signale."),
    )
    rappels_le = models.DateField(null=True, editable=False)  # dernier passage de `planning.rappels`
    mineurs_nominatifs = models.BooleanField(
        _("inscrire des mineurs par leur nom"),
        default=False,
        help_text=_("Éteint (conseillé), inscrivez plutôt le groupe seul, sans nom d'enfant. Allumé, chaque mineur a une fiche et une autorisation de ses responsables : sans elle, rien ne peut être planifié."),
    )
    mineurs_desaffecter = models.BooleanField(
        _("au retrait de l'accord d'un mineur, retirer ses services à venir"),
        default=False,
        help_text=_("Affectations, candidatures et réservations d'orgue à venir ; les responsables sont prévenus de ce qui est retiré. Éteint : rien n'est retiré, ils sont seulement alertés. Le passé n'est jamais touché."),
    )
    double_poste = models.BooleanField(
        _("une personne peut tenir plusieurs postes au même office"),
        default=False,
        help_text=_("Sinon, une personne choisie à un poste n'est plus proposée aux autres."),
    )
    # Règles de charge : elles avertissent, sans bloquer.
    repos_heures = limite(*LIMITES["repos_heures"], 11)
    services_jour = limite(*LIMITES["services_jour"], 0)
    services_semaine = limite(*LIMITES["services_semaine"], 0)
    jours_repos = limite(*LIMITES["jours_repos"], 0)
    charge_exceptions = models.BooleanField(
        _("permettre des limites propres à une personne"),
        default=False,
        help_text=_("Elles se règlent alors sur sa fiche. Décoché, celles déjà saisies sont gardées mais ne comptent plus."),
    )
    validite_liens = models.PositiveSmallIntegerField(
        _("durée des liens d'accès des extérieurs, en jours"),
        default=90,
        validators=[MinValueValidator(1), MaxValueValidator(730)],
    )
    exterieurs_se_proposent = models.BooleanField(
        _("les extérieurs peuvent se proposer"),
        default=False,
        help_text=_("Seulement en mode volontariat : depuis leur lien, pour les postes de leurs fonctions."),
    )
    taille_pdf = models.PositiveSmallIntegerField(
        _("taille maximale d'un PDF, en Mo"),
        default=500,
        validators=[MinValueValidator(1), MaxValueValidator(1000)],
        help_text=_("Partition ou recueil entier. Ne change pas les fichiers déjà déposés."),
    )
    class FeuilleChants(models.TextChoices):
        LIVRET = "livret", _("A4 paysage plié en livret (4 pages A5)")
        A4 = "a4", _("A4 portrait")
        A5 = "a5", _("A5 portrait")

    feuille_chants = models.CharField(_("format de la feuille de chants"), max_length=10, choices=FeuilleChants, default=FeuilleChants.LIVRET)
    feuille_paroles = models.BooleanField(_("imprimer les paroles sur la feuille de chants"), default=True)
    prevenir_brouillon = models.BooleanField(
        _("prévenir l'équipe quand un programme publié repasse en brouillon"),
        default=True,
        help_text=_("Ses membres ont peut-être déjà téléchargé leurs partitions."),
    )
    partitions_protegees = models.BooleanField(
        _("garder les partitions qui ont déjà servi"),
        default=True,
        help_text=_(
            "Un chant d'un office passé garde alors toujours au moins une partition : "
            "elle se remplace, mais la dernière ne se supprime pas."
        ),
    )
    # Éléments retirés de la page de garde (`forms.GARDE`) : un élément ajouté plus tard s'affichera donc.
    garde_sans = models.JSONField(default=list)
    # Vide : l'en-tête d'origine (voir `socle.feuille`).
    entete_programme = models.TextField(_("en-tête des programmes"), blank=True, max_length=1000)
    # Vide : la page de garde d'origine.
    couverture_recueil = models.TextField(_("page de garde des recueils personnalisés"), blank=True, max_length=1000)
    orgue_direct = models.BooleanField(
        _("utilisateurs : réserver un orgue sans validation"),
        default=True,
        help_text=_("Sinon, chaque demande attend la réponse de la gestion des orgues."),
    )
    orgue_direct_exterieurs = models.BooleanField(
        _("extérieurs : réserver un orgue sans validation"),
        default=False,
        help_text=_("Pour les extérieurs autorisés à réserver, par leur lien. Sinon, chaque demande attend la réponse de la gestion des orgues."),
    )
    orgue_public = models.BooleanField(
        _("formulaire public de demande d'orgue"),
        default=False,
        help_text=_(
            "Une page sans compte, pour les groupes de passage : son adresse s'affiche dans « Demandes et conflits ». "
            "Chaque demande attend la réponse de la gestion des orgues."
        ),
    )
    orgue_contact = models.EmailField(
        _("e-mail de contact pour les orgues"),
        blank=True,
        help_text=_("Il sert aussi d'adresse de réponse aux e-mails envoyés aux demandeurs."),
    )
    orgue_contact_public = models.BooleanField(_("l'afficher sur le formulaire public de demande"), default=False)
    orgue_contact_affiche = models.BooleanField(_("l'afficher sur les affiches de tribune"), default=False)
    # Seuls les modèles d'e-mail modifiés : {clé: {"sujet": …, "texte": …}} (voir `socle.emails`).
    emails = models.JSONField(default=dict, editable=False)
    # Mise en page de tous les e-mails, seulement ce qui diffère de l'origine (voir `socle.emails.reglages`).
    mise_en_page = models.JSONField(default=dict, editable=False)
    # Réglage par e-mail, seulement ce qui diffère de l'origine : {clé: {"envoyer": False, "confirmer": True}} (voir `socle.emails.action`).
    actions_email = models.JSONField(default=dict, editable=False)
    copie_debug = models.EmailField(
        _("copie de débogage des e-mails d'orgue"), blank=True, help_text=_("Débogage : reçoit en copie cachée les e-mails d'orgue (jamais ceux de compte : codes, liens, mot de passe). Vide : aucune.")
    )
    recap_jour = models.PositiveSmallIntegerField(
        _("jour du récapitulatif hebdomadaire"), choices=list(enumerate(JOURS)), default=0,
        help_text=_("Jour où chacun reçoit les changements de sa semaine à venir. Chacun peut le désactiver dans son profil."),
    )
    recap_le = models.DateField(null=True, editable=False)  # jour du dernier récapitulatif envoyé
    orgue_conflits = models.CharField(
        _("quand deux utilisations se chevauchent"),
        max_length=10,
        choices=Conflits.choices,
        default=Conflits.PRIORITE,
        help_text=_(
            "Office prioritaire : une réservation ne peut pas en gêner une autre ni un office ; un office ajouté ensuite passe, "
            "et les personnes sont prévenues. Toujours bloquer : l'office est refusé aussi, tant que l'orgue est réservé. "
            "Seulement avertir : tout est permis."
        ),
    )
    orgue_avant = models.PositiveSmallIntegerField(
        _("minutes avant l'office"), default=20, validators=[MaxValueValidator(240)]
    )
    orgue_apres = models.PositiveSmallIntegerField(
        _("minutes après l'office"), default=0, validators=[MaxValueValidator(240)]
    )
    delai_entretien = models.PositiveSmallIntegerField(
        _("prévenir d'une échéance d'entretien"),
        default=30,
        validators=[MaxValueValidator(365)],
        help_text=_("En jours avant l'échéance. 0 : jamais."),
    )
    # Données personnelles (voir `socle.donnees`) : seulement les durées changées, {clé: mois}.
    durees_donnees = models.JSONField(default=dict, editable=False)
    apercu_valide_le = models.DateTimeField(null=True, editable=False)  # sans cela, aucun effacement automatique
    apercu_regles = models.JSONField(default=list, editable=False)  # clés des règles existant à la validation
    alertes_donnees = models.BooleanField(_("m'alerter des données bientôt effacées"), default=True)
    # Information (voir `socle.donnees.page`) : un texte vide reprend le texte par défaut.
    mentions_texte = models.TextField(_("mentions légales"), blank=True)
    donnees_texte = models.TextField(_("page « Données personnelles »"), blank=True)
    cookies_texte = models.TextField(_("page « Cookies »"), blank=True)
    dpo_contact = models.CharField(_("contact du délégué à la protection des données"), max_length=200, blank=True)
    accord_public = models.BooleanField(_("demander l'accord sur les formulaires publics"), default=True)
    accord_comptes = models.BooleanField(_("demander l'accord des comptes à la première connexion"), default=False)
    couleur = models.CharField(_("couleur principale"), max_length=7, default="#2b4263", validators=COULEUR)
    menu_colore = models.BooleanField(_("menu de la couleur principale"), default=False)
    logo = models.FileField(_("logo"), blank=True)
    logo_fond = models.BooleanField(
        _("fond blanc derrière le logo"),
        default=False,
        help_text=_("Pour un logo foncé à fond transparent, peu lisible en mode sombre ou sur un menu coloré."),
    )
    favicon = models.FileField(_("icône d'onglet"), blank=True)
    entete = models.CharField(_("en haut du menu"), max_length=10, choices=Entete.choices, default=Entete.DEUX)
    entete_centre = models.BooleanField(_("centrer le logo et le nom"), default=False)
    connexion_entete = models.CharField(
        _("en haut de la page de connexion"),
        max_length=10,
        choices=[("", _("Comme dans le menu")), *Entete.choices],
        blank=True,
        help_text=_("Vaut aussi pour la page d'accès des extérieurs."),
    )
    connexion_centre = models.BooleanField(
        _("centrer le logo et le nom sur la page de connexion"),
        default=False,
        help_text=_("Sans effet si la page de connexion est « comme dans le menu »."),
    )
    tri_personnes = models.CharField(_("ordre des personnes"), max_length=10, choices=Tri.choices, default=Tri.NOM)
    debut_semaine = models.PositiveSmallIntegerField(
        _("début de la semaine des nouveaux comptes"),
        choices=Semaine.choices,
        default=Semaine.LUNDI,
        help_text=_("Chacun le change ensuite dans son profil."),
    )
    ecrire_champ = models.CharField(
        _("« Écrire à » : destinataires dans le champ"),
        max_length=3,
        choices=[("to", _("À")), ("cc", _("Cc")), ("bcc", _("Cci"))],
        default="to",
        help_text=_("Avec « Cci », les destinataires ne voient pas les adresses des autres."),
    )
    ecrire_copie = models.EmailField(
        _("copie des messages « Écrire à »"), blank=True, help_text=_("Adresse ajoutée en Cc à chaque message. Vide : aucune.")
    )
    journal_niveau = models.PositiveSmallIntegerField(
        _("niveau du journal"),
        choices=Niveau.choices,
        default=Niveau.INFO,
        help_text=_(
            "Debug : chaque création, modification et affectation ; le journal grossit vite. "
            "Info : publications, annulations, réglages et comptes. "
            "Warning : les droits, les suppressions et ce qui touche au passé. "
            "Critical : erreurs de l'application et connexions bloquées. Chaque niveau comprend les suivants."
        ),
    )
    # Jours de conservation, par niveau (`journal.purger`).
    journal_debug = conservation(Niveau.DEBUG, 15)
    journal_info = conservation(Niveau.INFO, 30)
    journal_warning = conservation(Niveau.WARNING, 90)
    journal_critical = conservation(Niveau.CRITICAL, 180)
    # Clés de `confirmations.ACTIONS` : une action ajoutée plus tard demandera donc confirmation.
    sans_confirmation = models.JSONField(default=list)

    class Meta:
        verbose_name = _("réglages")
        default_permissions = ()
        permissions = [
            ("modifier_instance", N("Modifier les réglages généraux")),
            ("regler_identite", N("Régler l'identité : nom, logo, couleurs")),
            ("regler_planning", N("Régler le planning")),
            ("regler_repertoire", N("Régler le répertoire")),
            ("regler_orgues", N("Régler les orgues")),
            ("regler_copie_debug", N("Régler la copie de débogage des e-mails")),
            ("regler_html_email", N("Écrire le HTML libre des e-mails")),
        ]

    def __str__(self):
        return self.nom

    @property
    def mcp_actif(self):
        from .versions import experimental

        return self.mcp and experimental()

    @property
    def intitule(self):
        """« Service // Organisation », ou l'organisation seule."""
        return f"{self.service} // {self.nom}" if self.service else self.nom

    @property
    def texte(self):
        return texte_sur(self.couleur)

    @property
    def entete_visiteur(self):
        return self.connexion_entete or self.entete

    @property
    def centre_visiteur(self):
        return self.connexion_centre if self.connexion_entete else self.entete_centre


class ImageMediatheque(models.Model):
    """Image réencodée en PNG, utilisable dans les e-mails (pied de page)."""

    nom = models.CharField(_("nom"), max_length=80)
    fichier = models.FileField(upload_to="mediatheque/")
    alt = models.CharField(_("texte de remplacement"), max_length=120, help_text=_("Lu à la place de l'image par les messageries qui ne l'affichent pas."))

    class Meta:
        default_permissions = ()
        ordering = ["nom"]

    def __str__(self):
        return self.nom

    def delete(self, *args, **kwargs):
        if any(lien.get("image") == self.pk for lien in Instance.objects.get().mise_en_page.get("liens", [])):
            raise models.ProtectedError("", {self})
        nom, stockage = self.fichier.name, self.fichier.storage
        resultat = super().delete(*args, **kwargs)
        transaction.on_commit(lambda: stockage.delete(nom))
        return resultat


def trier(personnes):
    """Comptes et extérieurs par ordre alphabétique, selon le réglage de l'instance, sans tenir compte des accents."""
    par_prenom = Instance.objects.get().tri_personnes == Instance.Tri.PRENOM

    def cle(p):
        noms = [p.nom, getattr(p, "prenom", "")]
        texte = " ".join(reversed(noms) if par_prenom else noms).strip()
        return "".join(c for c in normalize("NFD", texte.casefold()) if not combining(c)), p.pk

    return sorted(personnes, key=cle)


class Lieu(models.Model):
    nom = models.CharField(_("nom"), max_length=200, unique=True)
    adresse = models.CharField(_("adresse"), max_length=300, blank=True)
    occupe_aussi = models.ManyToManyField(
        "self",
        symmetrical=False,
        related_name="occupe_par",
        blank=True,
        verbose_name=_("un événement ici occupe aussi"),
        help_text=_("À sens unique : pour que l'inverse soit vrai, le cocher aussi sur l'autre lieu."),
    )

    class Meta:
        verbose_name = _("lieu")
        ordering = ["nom"]
        default_permissions = ()
        permissions = [("gerer_lieux", N("Gérer les lieux"))]

    def __str__(self):
        return self.nom

    @classmethod
    def occupants(cls):
        """{lieu: lieux où un événement l'occupe, lui compris}, par identifiants. Sans enchaînement : A → B → C ne fait pas A → C."""
        resultat = {pk: {pk} for pk in cls.objects.values_list("pk", flat=True)}
        for source, cible in cls.occupe_aussi.through.objects.values_list("from_lieu", "to_lieu"):
            resultat[cible].add(source)
        return resultat


class NotificationQuerySet(models.QuerySet):
    def envoyer(self, avis):
        """Seul chemin pour créer des notifications : chacun ne reçoit que ce qu'il a gardé dans son profil."""

        def gardee(a):
            if a.genre in a.destinataire.sans_notifications and not (a.destinataire.urgentes and a.urgente):
                return False
            with override(langue_de(a.destinataire)):
                a.texte = str(a.texte)  # un texte de `plus_tard` se compose ici
            return True

        return self.bulk_create(a for a in avis if gardee(a))


class Notification(models.Model):
    """Message affiché dans l'application. Le texte est copié pour survivre à ce qu'il décrit."""

    journal_sans = True

    class Genre(models.TextChoices):
        PRESENCE = "presence", _("Mes présences aux offices")
        EQUIPE = "equipe", _("Équipe : réponses, volontaires, postes à pourvoir")
        ABSENCES = "absences", _("Absences")
        REPERTOIRE = "repertoire", _("Partitions et programmes")
        ORGUES = "orgues", _("Orgues")
        RECAP = "recap", _("Récapitulatif hebdomadaire des changements")

    URGENT = timedelta(days=3)

    destinataire = models.ForeignKey(Utilisateur, models.CASCADE)
    date = models.DateTimeField(auto_now_add=True)
    texte = models.TextField()
    lien = models.CharField(max_length=200, blank=True)
    lue = models.BooleanField(default=False)
    genre = models.CharField(max_length=15, choices=Genre.choices, default=Genre.PRESENCE)
    importante = models.BooleanField(default=False)  # demande une réponse, ou change ce qui était prévu
    echeance = models.DateTimeField(null=True)  # début de ce dont elle parle

    objects = NotificationQuerySet.as_manager()

    class Meta:
        ordering = ["-date", "-pk"]
        default_permissions = ()

    @property
    def urgente(self):
        return bool(self.importante and self.echeance and now() < self.echeance <= now() + self.URGENT)

    @property
    def etat(self):
        """Étiquette (classe, texte), ou None. L'urgence dépend du jour où on la lit."""
        if self.echeance and self.echeance <= now():
            return "", _("Passé")
        if self.urgente:
            return "al", _("Urgent")
        return ("at", _("Important")) if self.importante else None


class Journal(models.Model):
    """Trace de ce qui se fait dans l'application (voir `journal.py`). Les noms sont copiés pour survivre aux comptes."""

    journal_sans = True

    Niveau = Niveau

    date = models.DateTimeField(auto_now_add=True)
    niveau = models.PositiveSmallIntegerField(choices=Niveau.choices, default=Niveau.INFO)
    module = models.CharField(max_length=20, default="socle")
    acteur = models.CharField(max_length=300)
    action = models.CharField(max_length=300)
    cible = models.CharField(max_length=300)
    detail = models.TextField(blank=True)

    class Meta:
        ordering = ["-date", "-pk"]
        default_permissions = ()
        permissions = [("voir_journal", N("Voir le journal"))]


class VersionPubliee(models.Model):
    """Dernière version à proposer, lue sur GitHub (`versions.py`) : une seule ligne."""

    journal_sans = True

    essai_le = models.DateField(null=True)
    lue_le = models.DateField(null=True)  # dernier essai réussi
    version = models.CharField(max_length=30, blank=True)  # vide : rien de plus récent
    nouveautes = models.TextField(blank=True)

    class Meta:
        default_permissions = ()


class ReglageSauvegarde(models.Model):
    """Sauvegardes automatiques (`sauvegarde.py`), réglages communs : une seule ligne. La phrase secrète n'est jamais enregistrée."""

    journal_important = True
    journal_secrets = ("sel", "cle")

    frequence_jours = models.PositiveSmallIntegerField(_("tous les (jours)"), default=1, validators=[MinValueValidator(1)])
    sel = models.CharField(max_length=32, blank=True, editable=False)
    cle = models.TextField(_("phrase secrète"), blank=True, editable=False)  # clé dérivée, chiffrée
    en_cours_depuis = models.DateTimeField(null=True, editable=False)

    class Meta:
        verbose_name = _("sauvegardes")
        default_permissions = ()

    def __str__(self):
        return str(self._meta.verbose_name)

    @classmethod
    def charger(cls):
        return cls.objects.get_or_create(pk=1)[0]


class EmplacementSauvegarde(models.Model):
    """Où déposer les sauvegardes : un emplacement de chaque mode au plus, avec sa conservation et son état."""

    journal_important = True
    journal_secrets = ("mot_de_passe",)

    class Mode(models.TextChoices):
        LOCAL = "local", _("Dossier du serveur")
        NEXTCLOUD = "nextcloud", _("Nextcloud")
        WEBDAV = "webdav", _("WebDAV")
        KDRIVE = "kdrive", _("kDrive (Infomaniak)")
        PCLOUD = "pcloud", _("pCloud")
        S3 = "s3", _("Stockage compatible S3")
        DROPBOX = "dropbox", _("Dropbox")
        GOOGLE = "google", _("Google Drive")

    mode = models.CharField(_("mode"), max_length=10, choices=Mode.choices, unique=True)
    conservation_jours = models.PositiveSmallIntegerField(_("conservation (jours, 0 : tout garder)"), default=30)
    url = models.URLField(_("adresse du dossier (https)"), max_length=500, blank=True)
    identifiant = models.CharField(_("identifiant"), max_length=200, blank=True)
    region = models.CharField(_("région"), max_length=50, blank=True)  # S3 seulement
    mot_de_passe = models.TextField(_("mot de passe"), blank=True, editable=False)  # chiffré : definir_mot_de_passe()
    reussie_le = models.DateTimeField(null=True, editable=False)
    echec_le = models.DateTimeField(null=True, editable=False)  # remis à vide par une réussite
    echec = models.TextField(blank=True, editable=False)
    # La phrase a changé : tout effacer après la prochaine réussite ici, même si l'envoi avec la nouvelle phrase a d'abord échoué.
    a_vider = models.BooleanField(default=False, editable=False)
    # Repris d'une sauvegarde restaurée : une autre instance se sert peut-être du même accès, ne jamais le révoquer.
    acces_partage = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ["mode"]
        verbose_name = _("emplacement de sauvegarde")
        default_permissions = ()

    def __str__(self):
        return str(self.get_mode_display())

    def definir_mot_de_passe(self, texte):
        self.mot_de_passe = chiffrer(texte)


class ReglageEmail(models.Model):
    """Serveur d'envoi des e-mails : une seule ligne, absente tant que rien n'est réglé."""

    journal_important = True
    journal_secrets = ("mot_de_passe", "autorite")  # l'autorité n'est pas secrète, mais illisible au journal

    SANS_EXPEDITEUR = "webmaster@localhost"

    hote = models.CharField(_("serveur"), max_length=255, blank=True)
    port = models.PositiveIntegerField(_("port"), default=587, validators=[MinValueValidator(1), MaxValueValidator(65535)])
    identifiant = models.CharField(_("identifiant"), max_length=320, blank=True)
    mot_de_passe = models.TextField(_("mot de passe"), blank=True, editable=False)  # chiffré : definir_mot_de_passe()
    expediteur = models.CharField(_("expéditeur"), max_length=320, blank=True)  # une adresse, ou « Nom <adresse> »
    autorite = models.TextField(_("certificat d'autorité"), blank=True)  # PEM, en plus des autorités du système

    class Meta:
        verbose_name = _("serveur d'e-mails")
        default_permissions = ()

    def __str__(self):
        return str(self._meta.verbose_name)

    @classmethod
    def charger(cls):
        return cls.objects.first() or cls(pk=1)  # sans écrire : lu par des pages publiques

    def definir_mot_de_passe(self, texte):
        self.mot_de_passe = chiffrer(texte)

    @property
    def configure(self):
        return bool(self.hote) and not settings.DEMO

    @property
    def illisible(self):
        return bool(self.mot_de_passe) and dechiffrer(self.mot_de_passe) is None

    @property
    def adresse_expediteur(self):
        return self.expediteur or self.identifiant or self.SANS_EXPEDITEUR

    def parametres(self):
        """Arguments de `emails.EmailBackend`."""
        ssl = self.port == 465
        return {
            "host": self.hote if self.configure else "", "port": self.port, "username": self.identifiant, "password": dechiffrer(self.mot_de_passe) or "",
            "use_ssl": ssl, "use_tls": bool(self.identifiant or self.autorite) and not ssl, "autorite": self.autorite,
        }
