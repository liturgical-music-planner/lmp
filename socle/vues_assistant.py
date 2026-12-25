"""Assistant de configuration : des questions simples, puis un récapitulatif ; rien n'est enregistré avant « Appliquer ».

Administrateur seulement, relançable à tout moment. Les réponses attendent dans la session (aucun secret), les
formulaires des réglages les valident, et rien n'est jamais supprimé. Le serveur d'e-mails et les sauvegardes,
qui ont des secrets, gardent leurs pages : l'assistant y mène et les retrouve ensuite.
"""

import base64
from datetime import timedelta
from functools import wraps

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.datastructures import MultiValueDict
from django.utils.dates import WEEKDAYS
from django.utils.text import Truncator
from django.utils.timezone import localdate, localtime, now
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache

from planning.calendrier_aelf import mettre_a_jour
from planning.forms import OfficeCreationForm
from planning.models import Fonction, ImportAelf, Office, TypeOffice

from .droits import journaliser
from .forms import LIMITES, DonneesForm, GeneralForm, IdentiteForm, OrguesForm, PlanningForm, RepertoireForm
from .models import Instance, Lieu

SESSION = "assistant"  # {écran: réponses}
RETOUR = "assistant_retour"  # posé par les écrans qui mènent à une page des réglages (voir base.html)
SEMAINES = [0, 4, 13, 26, 52]

# Écrans faits d'une partie d'un formulaire des réglages : (question, explication, formulaire, {champ: question posée}).
# Libellé vide : celui du formulaire.
REGLAGES = {
    "identite": (gettext_lazy("Comment vous présentez-vous ?"), gettext_lazy("Ces noms s'affichent en haut des pages et dans les e-mails."), IdentiteForm, {
        "nom": gettext_lazy("Nom de la paroisse ou de l'organisation"), "service": gettext_lazy("Nom de l'équipe (facultatif)")}),
    "logo": (gettext_lazy("Avez-vous un logo ?"), gettext_lazy("Facultatif."), IdentiteForm, {"logo": ""}),
    "couleur": (gettext_lazy("Quelle couleur vous ressemble ?"), "", IdentiteForm, {
        "couleur": "", "menu_colore": gettext_lazy("Colorer aussi le menu")}),
    "affectations": (gettext_lazy("Comment les personnes sont-elles choisies pour un office ?"), "", PlanningForm, {
        "mode_affectation": gettext_lazy("Chez vous, une personne est"), "double_poste": ""}),
    "limites": (gettext_lazy("Jusqu'où peut-on solliciter une même personne ?"), gettext_lazy("Zéro : pas de limite."), PlanningForm,
                dict.fromkeys([*LIMITES, "charge_exceptions"], "")),
    "rappels": (gettext_lazy("Quand faut-il vous alerter et rappeler les choses ?"), "", PlanningForm,
                dict.fromkeys(["rappels", "recap_jour", "delai_vacants", "delai_brouillons", "delai_reponses"], "")),
    "exterieurs": (gettext_lazy("Faites-vous appel à des personnes extérieures, sans compte ?"), "", PlanningForm,
                   dict.fromkeys(["exterieurs_se_proposent", "validite_liens"], "")),
    "mineurs": (gettext_lazy("Des mineurs participent-ils aux offices ?"), "", PlanningForm,
                dict.fromkeys(["mineurs_nominatifs", "mineurs_desaffecter"], "")),
    "repertoire": (gettext_lazy("Comment préparez-vous les chants ?"), "", RepertoireForm,
                   dict.fromkeys(["partitions_protegees", "feuille_chants", "feuille_paroles", "prevenir_brouillon"], "")),
    "orgues": (gettext_lazy("Comment se réservent vos orgues ?"), gettext_lazy("Sans orgue, passez cette question."), OrguesForm,
               dict.fromkeys(["orgue_direct", "orgue_public", "orgue_contact", "orgue_conflits"], "")),
    "calendrier": (gettext_lazy("Quel calendrier liturgique suivez-vous ?"), "", GeneralForm, {"zone_aelf": "", "aelf_auto": ""}),
    "contact": (gettext_lazy("Qui répond aux questions sur les données personnelles ?"), "", DonneesForm,
                dict.fromkeys(["dpo_contact", "accord_public", "accord_comptes"], "")),
    "durees": (gettext_lazy("Combien de temps gardez-vous les données ?"), gettext_lazy("Rien n'est effacé automatiquement avant que vous l'ayez validé dans Réglages › Données personnelles."), DonneesForm, None),
    "mentions": (gettext_lazy("Que doivent dire vos mentions légales ?"), gettext_lazy("Vide : texte par défaut."), DonneesForm, {"mentions_texte": ""}),
}
LIENS = {
    "serveur": (gettext_lazy("Comment partent vos e-mails ?"), gettext_lazy("Le serveur d'envoi se règle et s'essaie sur sa page, où l'enregistrement est immédiat. Sans lui, aucun e-mail ne part."), "reglages_serveur_email", gettext_lazy("Régler le serveur d'e-mails")),
    "sauvegardes": (gettext_lazy("Où garder les sauvegardes ?"), gettext_lazy("Elles se règlent sur leur page, où l'enregistrement est immédiat."), "reglages_sauvegardes", gettext_lazy("Régler les sauvegardes")),
}
ECRANS = [
    "identite", "logo", "couleur", "lieux", "postes", "offices", "besoins", "affectations", "limites", "rappels", "exterieurs",
    "mineurs", "repertoire", "orgues", "calendrier", "serveur", "sauvegardes", "contact", "durees", "mentions", "recapitulatif",
]


def administrateur(vue):
    @wraps(vue)
    def garde(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return vue(request, *args, **kwargs)

    return never_cache(garde)


def adresse(ecran):
    return reverse("assistant_ecran", args=[ecran])


# Formulaires


def fichiers(reponse):
    logo = reponse.get("fichier")
    return {"logo": SimpleUploadedFile(logo["nom"], base64.b64decode(logo["b64"]))} if logo else None


def reglage(ecran, data=None, files=None, initial=None):
    """Le formulaire des réglages réduit aux champs de l'écran (et à ceux que son `save` exige)."""
    _q, _i, classe, champs = REGLAGES[ecran]
    form = classe(data, files, instance=Instance.objects.get(), initial=initial)
    if champs is None:
        champs = {nom: "" for nom in form.fields if nom.startswith("duree_")}
    exiges = [n for n in form.fields if (classe is DonneesForm and n.startswith("duree_")) or (classe is RepertoireForm and n == "garde")]
    for nom in [*form.fields]:
        if nom not in champs and nom not in exiges:
            del form.fields[nom]
        elif nom not in champs:
            form.fields[nom].widget = form.fields[nom].hidden_widget()  # exigé à l'enregistrement, sans être demandé ici
        elif isinstance(form.fields[nom], forms.BooleanField):
            form.fields[nom].label_suffix = ""
    for nom, libelle in champs.items():
        if libelle:
            form.fields[nom].label = libelle
    if data is not None:
        for nom in exiges:
            if nom not in champs:
                form.data = form.data.copy()  # un `|` sur la saisie du navigateur en ferait des listes
                valeur = form[nom].initial
                if isinstance(valeur, list) and isinstance(form.data, MultiValueDict):
                    form.data.setlist(nom, valeur)
                else:
                    form.data[nom] = valeur
    form.affiches = list(champs)
    return form


class NomsForm(forms.Form):
    """Renommer l'existant et ajouter des noms (lieux, postes) ; rien ne se supprime."""

    nouveaux = forms.CharField(
        label=gettext_lazy("À ajouter, un par ligne"), required=False, widget=forms.Textarea(attrs={"rows": 4}))

    def __init__(self, modele, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.longueur = modele._meta.get_field("nom").max_length
        self.existants = {f"n{o.pk}": o for o in modele.objects.all()}
        for cle, objet in reversed(self.existants.items()):
            self.fields[cle] = forms.CharField(
                label=_("Déjà enregistré : %s") % objet.nom, max_length=self.longueur, initial=objet.nom, required=False)  # vide : inchangé
        self.order_fields([*self.existants])

    def clean(self):
        donnees = super().clean()
        pris = [(donnees.get(c) or o.nom).casefold() for c, o in self.existants.items()]
        if len(pris) != len(set(pris)):
            raise ValidationError(_("Deux noms sont identiques."))
        for cle, objet in self.existants.items():  # échanger deux noms heurterait l'unicité à l'enregistrement
            if (nom := donnees.get(cle)) and any(nom.casefold() == o.nom.casefold() for o in self.existants.values() if o != objet):
                self.add_error(cle, _("Ce nom est déjà porté par un autre."))
        ajouts = {}
        for ligne in donnees.get("nouveaux", "").splitlines():
            if nom := ligne.strip():
                if len(nom) > self.longueur:
                    self.add_error("nouveaux", _("Nom trop long : %s") % Truncator(nom).chars(40))
                elif nom.casefold() not in pris:
                    ajouts.setdefault(nom.casefold(), nom)
        donnees["ajouts"] = list(ajouts.values())
        return donnees


def noms_prevus(modele, reponse):
    """{nom final: objet existant ou None}, réponses de l'écran des noms comprises."""
    form = NomsForm(modele, reponse) if reponse else None
    if not form or not form.is_valid():
        return {o.nom: o for o in modele.objects.all()}
    return {form.cleaned_data[c] or o.nom: o for c, o in form.existants.items()} | dict.fromkeys(form.cleaned_data["ajouts"])


class HabitudeForm(forms.Form):
    nom = forms.CharField(label=gettext_lazy("Quel office ? (messe, vêpres…)"), max_length=100)
    jour = forms.TypedChoiceField(label=gettext_lazy("Jour"), coerce=int, choices=WEEKDAYS.items(), initial=0)  # sans initial, une ligne vide compte comme remplie
    heure = forms.TimeField(label=gettext_lazy("Heure"), widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"))
    lieu = forms.ChoiceField(label=gettext_lazy("Lieu"), required=False)

    def __init__(self, *args, lieux, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["lieu"].choices = [("", "—"), *((n, n) for n in lieux)]


class SemainesForm(forms.Form):
    semaines = forms.TypedChoiceField(
        label=gettext_lazy("Préparer aussi le planning"), coerce=int, required=False, empty_value=0,
        choices=[(n, gettext_lazy("Non") if not n else gettext_lazy("%d semaines, en brouillon") % n) for n in SEMAINES],
    )


def habitudes_existantes(renommes):
    """Les séries à venir, ramenées à une ligne par (office, jour, heure, lieu). `renommes` : {ancien lieu: nouveau nom}."""
    lignes = {}
    for o in Office.objects.filter(debut__gte=now(), serie__isnull=False, annule=False).select_related("type", "lieu"):
        debut = localtime(o.debut)
        cle = (o.type.nom, debut.weekday(), debut.strftime("%H:%M"), renommes.get(o.lieu.nom, o.lieu.nom) if o.lieu else "")
        lignes[cle] = dict(zip(("nom", "jour", "heure", "lieu"), cle))
    return sorted(lignes.values(), key=lambda h: (h["jour"], h["heure"]))


def habitudes(reponses, data=None):
    """(jeu de lignes, choix des semaines)."""
    prevus = noms_prevus(Lieu, reponses.get("lieux"))
    lieux = list(prevus)
    if data is None:
        reponse = reponses.get("offices")
        initial = reponse["lignes"] if reponse else habitudes_existantes({o.nom: n for n, o in prevus.items() if o})
        semaines = SemainesForm(initial=reponse and {"semaines": reponse["semaines"]})
    else:
        initial, semaines = None, SemainesForm(data)
    jeu = forms.formset_factory(HabitudeForm, extra=3, max_num=50, validate_max=True)
    return jeu(data, initial=initial, form_kwargs={"lieux": lieux}, prefix="h"), semaines


def types_prevus(reponses):
    """{nom: type existant ou None} : les types en place et ceux des habitudes."""
    types = {t.nom: t for t in TypeOffice.objects.all()}
    connus = {n.casefold() for n in types}
    for ligne in reponses.get("offices", {}).get("lignes", []):
        if ligne["nom"].casefold() not in connus:
            connus.add(ligne["nom"].casefold())
            types[ligne["nom"]] = None
    return types


class GrilleForm(forms.Form):
    """Combien de personnes de chaque poste à chaque office."""

    def __init__(self, reponses, *args, **kwargs):
        super().__init__(*args, **kwargs)
        postes = noms_prevus(Fonction, reponses.get("postes"))
        self.cases = {}
        for i, (office, type_office) in enumerate(types_prevus(reponses).items()):
            actuels = type_office.besoins() if type_office else {}
            for j, (poste, fonction) in enumerate(postes.items()):
                actuel = actuels.get(fonction, 0) if fonction else 0
                self.cases[f"b{i}_{j}"] = (office, poste, actuel)
                self.fields[f"b{i}_{j}"] = forms.IntegerField(label=f"{office} – {poste}", min_value=0, max_value=50, initial=actuel)

    def reponse(self):
        """Ce qui change seulement : {office: {poste: nombre}}."""
        changes = {}
        for cle, (office, poste, actuel) in self.cases.items():
            if self.cleaned_data[cle] != actuel:
                changes.setdefault(office, {})[poste] = self.cleaned_data[cle]
        return changes


# Récapitulatif et application


def lisible(champ, valeur):
    if isinstance(champ, forms.FileField):
        return getattr(valeur, "name", "") or _("aucun")
    if isinstance(champ, forms.BooleanField):
        return _("oui") if valeur else _("non")
    if valeur in (None, ""):
        return _("vide")
    choix = {str(k): v for k, v in getattr(champ, "choices", [])}
    return Truncator(str(choix.get(str(valeur), valeur))).chars(80)


def plan(reponses):
    """[(libellé du changement, action)] dans l'ordre d'application ; une saisie devenue invalide lève ValidationError."""
    lignes = []

    def valide(form):
        if not form.is_valid():
            erreurs = [f"{form.fields[n].label if n in form.fields else ''} {' '.join(e)}".strip() for n, e in form.errors.items()]
            raise ValidationError(erreurs)
        return form

    for ecran, modele, genre in (("lieux", Lieu, _("Lieu")), ("postes", Fonction, _("Poste"))):
        if ecran not in reponses:
            continue
        form = valide(NomsForm(modele, reponses[ecran]))
        for cle, objet in form.existants.items():
            if (nom := form.cleaned_data.get(cle)) and nom != objet.nom:
                lignes.append((f"{genre} : {objet.nom} → {nom}", lambda o=objet, n=nom: (setattr(o, "nom", n), o.save())))
        for nom in form.cleaned_data["ajouts"]:
            lignes.append((_("%(genre)s à ajouter : %(nom)s") % {"genre": genre, "nom": nom}, lambda m=modele, n=nom: m.objects.create(nom=n)))

    lignes += plan_offices(reponses)

    for ecran in REGLAGES:
        if ecran not in reponses:
            continue
        reponse = reponses[ecran]
        form = valide(reglage(ecran, reponse["data"], fichiers(reponse)))
        changes = [n for n in form.changed_data if n in form.affiches]
        for nom in changes:
            champ = form.fields[nom]
            avant = lisible(champ, form[nom].initial)
            lignes.append((f"{champ.label} : {avant} → {lisible(champ, form.cleaned_data[nom])}", None))
        if changes:  # le formulaire est refait à l'application : l'instance a pu changer entre deux écrans
            lignes.append((None, lambda e=ecran, r=reponse: valide(reglage(e, r["data"], fichiers(r))).save()))

    if reponses.get("calendrier", {}).get("importer"):
        lignes.append((_("Importer le calendrier liturgique"), mettre_a_jour))
    return lignes


def plan_offices(reponses):
    habituels = reponses.get("offices", {})
    besoins = reponses.get("besoins", {})
    rythme = habituels.get("lignes", [])
    types = types_prevus(reponses)
    par_nom = {n.casefold(): n for n in types}
    lignes = []
    prevus = noms_prevus(Lieu, reponses.get("lieux"))
    if inconnus := {r["lieu"] for r in rythme if r["lieu"] and r["lieu"] not in prevus}:  # renommé ou retiré depuis la saisie
        raise ValidationError(_("Lieu introuvable : %s. Revenez à la question sur les offices.") % ", ".join(sorted(inconnus)))

    def lieu(nom):
        return Lieu.objects.get(nom=nom) if nom else None

    def creer_type(nom, lieu_nom):
        TypeOffice.objects.create(nom=nom, lieu=lieu(lieu_nom))

    def regler_lieu(type_office, lieu_nom):
        type_office.lieu = lieu(lieu_nom)
        type_office.save()

    for nom, type_office in types.items():
        lieux = {r["lieu"] for r in rythme if par_nom[r["nom"].casefold()] == nom}
        commun = lieux.pop() if len(lieux) == 1 else ""
        if not type_office:
            lignes.append((_("Type d'office à ajouter : %s") % nom, lambda n=nom, x=commun: creer_type(n, x)))
        elif commun and (not type_office.lieu or type_office.lieu.nom != commun):
            lignes.append((_("Lieu habituel de « %(office)s » : %(lieu)s") % {"office": nom, "lieu": commun}, lambda t=type_office, x=commun: regler_lieu(t, x)))

    def regler(office, nombres):
        fonctions = {f.nom: f for f in Fonction.objects.all()}
        TypeOffice.objects.get(nom=office).regler_besoins({fonctions[p]: n for p, n in nombres.items() if p in fonctions})

    for office, nombres in besoins.items():
        if office in types:
            detail = ", ".join(f"{p} : {n}" for p, n in nombres.items())
            lignes.append((_("Personnes pour « %(office)s » : %(detail)s") % {"office": office, "detail": detail}, lambda o=office, n=nombres: regler(o, n)))

    if semaines := habituels.get("semaines"):
        for r in rythme:
            r = r | {"nom": par_nom[r["nom"].casefold()]}
            libelle = _("%(office)s le %(jour)s à %(heure)s : %(n)d semaines en brouillon (les offices déjà là ne sont pas doublés)")
            lignes.append((
                libelle % {"office": r["nom"], "jour": str(WEEKDAYS[r["jour"]]).lower(), "heure": r["heure"], "n": semaines},
                lambda r=r: creer_offices(r, semaines),
            ))
    return lignes


def creer_offices(ligne, semaines):
    """Par le formulaire de création des offices ; ceux qui existent déjà (même type, même moment) sont laissés."""
    demain = localdate() + timedelta(days=1)
    premier = demain + timedelta(days=(ligne["jour"] - demain.weekday()) % 7)
    lieu = Lieu.objects.filter(nom=ligne["lieu"]).first()
    form = OfficeCreationForm(MultiValueDict({
        "type": [str(TypeOffice.objects.get(nom=ligne["nom"]).pk)], "date": [premier.isoformat()], "heure": [ligne["heure"]],
        "lieu": [str(lieu.pk) if lieu else ""], "repetition": ["semaine"],
        "jusqu_au": [(premier + timedelta(weeks=semaines - 1)).isoformat()],
    }))
    if not form.is_valid():
        raise ValidationError([" ".join(e) for e in form.errors.values()])
    # Sans lieu précisé, tout office à ce moment compte.
    form.offices = [o for o in form.offices
                    if not Office.objects.filter(type=o.type, debut=o.debut, **({"lieu": o.lieu} if o.lieu else {})).exists()]
    form.save()


# Écrans


def page(request, titre, ecran=None, **contexte):
    if ecran:
        rang = ECRANS.index(ecran)
        contexte |= {"rang": rang + 1, "total": len(ECRANS), "precedent": adresse(ECRANS[rang - 1]) if rang else reverse("assistant")}
    return render(request, "socle/configuration.html", {"titre": titre, "ecran": ecran, **contexte})


@administrateur
def accueil(request):
    if request.method == "POST":
        request.session[SESSION] = {}
        request.session.pop(RETOUR, None)
        return redirect(adresse(ECRANS[0]))
    intro = _("Quelques questions sur vos habitudes. Chacune peut être passée. Rien n'est enregistré avant le récapitulatif, et rien n'est jamais supprimé.")
    return page(request, _("Configurons votre application"), form=forms.Form(), intro=intro, suivant=_("Commencer"), precedent=reverse("reglages"))


@administrateur
def ecran(request, nom):
    if nom not in ECRANS:
        return redirect("assistant")
    reponses = request.session.get(SESSION, {})
    if nom == "recapitulatif":
        return recapitulatif(request, reponses)
    suite = adresse(ECRANS[ECRANS.index(nom) + 1])

    def retenir(reponse):
        if reponse is None:
            reponses.pop(nom, None)
        else:
            reponses[nom] = reponse
        request.session[SESSION] = reponses
        return redirect(suite)

    post = request.POST if request.method == "POST" else None
    if post and "passer" in post:
        return retenir(None)
    if nom in LIENS:
        titre, intro, vers, libelle = LIENS[nom]
        request.session[RETOUR] = adresse(nom)
        return page(request, titre, nom, intro=intro, lien=(reverse(vers), libelle), apres=suite)

    if nom in ("lieux", "postes"):
        modele = Lieu if nom == "lieux" else Fonction
        titre, intro = (
            (_("Où se tiennent vos offices ?"), _("Une ligne par église ou chapelle. Si un événement dans un lieu en occupe un autre, cela se règle ensuite dans Lieux."))
            if nom == "lieux"
            else (_("De qui avez-vous besoin aux offices ?"), _("Un poste par ligne : chantre, organiste, animateur…"))
        )
        form = NomsForm(modele, post, initial=reponses.get(nom))
        if form.is_valid():
            return retenir({k: v for k, v in form.cleaned_data.items() if k != "ajouts"})
    elif nom == "offices":
        jeu, semaines = habitudes(reponses, post)
        if post and all([jeu.is_valid(), semaines.is_valid()]):
            saisies = [
                {"nom": f["nom"], "jour": f["jour"], "heure": f["heure"].strftime("%H:%M"), "lieu": f["lieu"]}
                for f in jeu.cleaned_data if f
            ]
            return retenir({"lignes": saisies, "semaines": semaines.cleaned_data["semaines"]})
        intro = _("Une ligne par office qui revient chaque semaine. Sans planning préparé, seuls les types d'office sont créés. Modifier une ligne n'efface aucun office existant.")
        return page(request, _("Quels sont vos offices habituels ?"), nom, form=jeu, semaines=semaines, intro=intro)
    elif nom == "besoins":
        ancienne = reponses.get(nom, {})
        initial = {}
        form = GrilleForm(reponses, post, initial=initial)
        initial |= {cle: ancienne[o][p] for cle, (o, p, _a) in form.cases.items() if p in ancienne.get(o, {})}
        if form.is_valid():
            return retenir(form.reponse())
        titre = _("Combien de personnes faut-il à chaque office ?")
        intro = "" if form.fields else _("Ajoutez d'abord des offices et des postes, ou passez cette question.")
    else:
        titre, intro = REGLAGES[nom][:2]
        ancienne = reponses.get(nom, {})
        files = request.FILES or (fichiers(ancienne) if post else None)
        form = reglage(nom, post, files, initial=ancienne.get("data"))
        if nom == "calendrier":
            importe = ImportAelf.charger().demande_le
            form.fields["importer"] = forms.BooleanField(
                label=_("Importer le calendrier à la fin"), label_suffix="", required=False,
                initial=ancienne.get("importer", not importe))
        if nom == "mentions":  # l'aide des réglages renvoie à des éléments absents de cet écran
            form.fields["mentions_texte"].help_text = _("Mise en forme Markdown.")
        if nom == "logo" and ancienne.get("fichier"):
            intro = _("Un nouveau logo est choisi. Envoyez-en un autre pour le remplacer.")
        if form.is_valid():
            reponse = {"data": {n: form[n].value() for n in form.fields if n in form.affiches and n != "logo"}}
            if nom == "calendrier":
                reponse["importer"] = form.cleaned_data["importer"]
            if nom == "logo":
                if logo := request.FILES.get("logo"):
                    logo.seek(0)
                    reponse["fichier"] = {"nom": logo.name, "b64": base64.b64encode(logo.read()).decode()}
                elif "fichier" in ancienne:
                    reponse["fichier"] = ancienne["fichier"]
                else:
                    return retenir(None)
            return retenir(reponse)
    return page(request, titre, nom, form=form, intro=intro)


def recapitulatif(request, reponses):
    erreurs, lignes = [], []
    try:
        lignes = plan(reponses)
        if request.method == "POST":
            with transaction.atomic():
                Instance.objects.select_for_update().get()  # deux envois simultanés ne doublent rien
                for _libelle, action in plan(reponses):
                    if action:
                        action()
                journaliser(request.user, gettext_lazy("Assistant de configuration appliqué"), gettext_lazy("Instance"))
            request.session.pop(SESSION, None)
            request.session.pop(RETOUR, None)
            messages.success(request, _("Changements appliqués."))
            return redirect("reglages")
    except ValidationError as e:
        erreurs = e.messages
    changements = [libelle for libelle, _a in lignes if libelle]
    return page(
        request, _("Voici ce qui va changer"), "recapitulatif", form=forms.Form(), changements=changements, erreurs=erreurs,
        intro="" if changements or erreurs else _("Rien ne change."), suivant=_("Appliquer"),
    )
