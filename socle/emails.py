"""E-mails de l'application : modèles d'orgue modifiables (`Instance.emails`), mise en page commune (`Instance.mise_en_page`), texte et HTML."""

import base64
import logging
import re
from email.mime.image import MIMEImage
from html.parser import HTMLParser

from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends import smtp
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.functional import cached_property, lazy
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.translation import get_language, override
from django.utils.translation import gettext_lazy as _

from .droits import journaliser
from .journal import demandeur
from .langues import langue_instance
from .models import ImageMediatheque, Instance, Journal, ReglageEmail, texte_sur

VARIABLE = re.compile(r"\{(\w+)\}")
LIBELLE = re.compile(r"^([^:{}]{1,40}?)\s*:\s+(\S.*)$")
COMMUNES = ("contact", "organisation")
MAGIQUES = (("png", b"\x89PNG"), ("jpeg", b"\xff\xd8\xff"), ("gif", b"GIF8"))

# Mise en page : les choix permis, et l'origine. Tout le reste est ramené à l'origine à la lecture.
CHOIX = {
    "fond": ("#f3f5f5", "#ffffff", "#faf6ee", "#eef3f8"),
    "logo": ("gauche", "centre", "sans"),
    "logo_taille": (32, 48, 64, 96),
    "largeur": (480, 560, 600, 680),
    "bouton": ("plein", "contour"),
}
ORIGINE = {"fond": "#f3f5f5", "logo": "gauche", "logo_taille": 48, "largeur": 600, "bouton": "plein", "accent": "", "arrondi": True, "pied": "", "liens": [], "etats": {}, "html": ""}
VERT, ROUGE, ORANGE = "#1f7a3d", "#b3202a", "#b45309"
# Couleur de départ de chaque e-mail d'orgue ; absente : la couleur d'accent.
ETATS = {"orgue_acceptee": VERT, "orgue_reduite": ORANGE, "orgue_deplacee": ORANGE, "orgue_annulee": ROUGE, "orgue_refusee": ROUGE}
LIENS_MAX, PIED_MAX = 5, 300
ADRESSE = re.compile(r"(https?://[^\s<>\"'\\\x00-\x1f\x7f]+|mailto:[^\s<>\"'\\\x00-\x1f\x7f@]+@[^\s<>\"'\\\x00-\x1f\x7f]+)\Z")


def lien_valide(url):
    """Adresse https, http ou mailto, rien d'autre (ni `javascript:`, ni `data:`)."""
    return isinstance(url, str) and len(url) <= 300 and bool(ADRESSE.match(url))


HTML_MAX, MARQUEUR = 20000, "{contenu}"
# HTML libre : liste blanche (mise en page d'e-mail, sans image ni style global).
BALISES = {"table", "thead", "tbody", "tfoot", "tr", "td", "th", "div", "span", "p", "br", "hr", "a", "b", "strong", "i", "em", "u", "small", "center", "h1", "h2", "h3", "h4", "ul", "ol", "li"}
VIDES = {"br", "hr"}
ATTRIBUTS = {"style", "class", "align", "valign", "width", "height", "cellpadding", "cellspacing", "border", "bgcolor", "colspan", "rowspan", "role", "title", "lang", "dir", "href"}
STYLE_REFUSE = re.compile(r"url\s*\(|expression|@import|javascript|behaviou?r|binding|position|z-index|float|opacity|filter|transform|\\|/\*", re.I)


class _Controle(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.erreurs, self.balises, self.texte = [], 0, ""

    def _refuser(self, message):
        if message not in self.erreurs:
            self.erreurs.append(message)

    def handle_starttag(self, tag, attrs):
        self.balises += 1
        if tag not in BALISES:
            return self._refuser(_("Balise non permise : <%s>.") % tag)
        for nom, valeur in attrs:
            if nom not in ATTRIBUTS:  # refuse aussi les gestionnaires on*
                self._refuser(_("Attribut non permis : %s.") % nom)
            elif nom == "href" and (tag != "a" or not lien_valide(valeur or "")):
                self._refuser(_("Adresse attendue : https://…, http://… ou mailto:…"))
            elif nom == "style" and STYLE_REFUSE.search(valeur or ""):
                self._refuser(_("Style non permis (adresse d'image ou code dans un style)."))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.balises += 1
        if tag not in BALISES:
            self._refuser(_("Balise non permise : </%s>.") % tag)

    def handle_data(self, data):
        self.texte += data

    def _nu(self, *_a):  # commentaire, déclaration, instruction, CDATA
        self.balises += 1
        self._refuser(_("Commentaires et déclarations non permis."))

    handle_comment = handle_decl = handle_pi = unknown_decl = _nu


def verifier_html(html):
    """Erreurs (liste de textes, vide si le HTML libre est acceptable) : `{contenu}` une seule fois, dans un texte ; balises et attributs de la liste blanche seulement."""
    if len(html) > HTML_MAX:
        return [_("Trop long : %d caractères au plus.") % HTML_MAX]
    controle = _Controle()
    controle.feed(html)
    controle.close()
    erreurs = controle.erreurs
    if controle.texte.count(MARQUEUR) != 1 or html.count(MARQUEUR) != 1:
        erreurs.append(_("Le marqueur %s doit figurer une seule fois, dans le texte.") % MARQUEUR)
    if html.count("<") != controle.balises and not erreurs:  # un « < » que l'analyseur n'a pas pris pour une balise : un navigateur pourrait la lire autrement
        erreurs.append(_("Balise mal formée : écrivez « &lt; » pour un « < » dans le texte."))
    return erreurs


def reglages(instance):
    """Mise en page en vigueur : ce qui est enregistré, ramené à des valeurs permises."""
    m = instance.mise_en_page
    r = {k: m[k] if m.get(k) in CHOIX[k] else ORIGINE[k] for k in CHOIX}
    r["accent"] = m["accent"] if re.fullmatch(r"#[0-9a-fA-F]{6}", str(m.get("accent"))) else ""
    r["arrondi"] = m.get("arrondi") is not False
    r["pied"] = str(m.get("pied", ""))[:PIED_MAX]
    html = m.get("html")  # un HTML libre invalide (modifié à la main en base) est ignoré : on retombe sur la mise en page visuelle
    r["html"] = html if isinstance(html, str) and html.strip() and not verifier_html(html) else ""
    etats = m.get("etats")  # une couleur par modèle d'orgue ; vide : la couleur d'accent
    etats = etats if isinstance(etats, dict) else {}
    r["etats"] = ETATS | {c: v for c, v in etats.items() if c in MODELES and re.fullmatch(r"(#[0-9a-fA-F]{6})?", str(v))}
    liens = m.get("liens", [])
    r["liens"] = [
        {"libelle": str(l.get("libelle", ""))[:40], "url": l["url"], "image": l.get("image") if isinstance(l.get("image"), int) else None}
        for l in (liens[:LIENS_MAX] if isinstance(liens, list) else []) if isinstance(l, dict) and lien_valide(l.get("url")) and l.get("libelle")
    ]
    return r


def _texte(*paragraphes):
    """Paragraphes séparés par une ligne vide ; un tuple est un paragraphe de plusieurs lignes."""
    return "\n\n".join("\n".join(map(str, p)) if isinstance(p, tuple) else str(p) for p in paragraphes)


texte = lazy(_texte, str)


def _modele(titre, sujet, intro, bloc, fin=(), variables=()):
    corps = texte(
        _("Madame, Monsieur,"), intro, bloc, *fin,
        _("Pour toute question, vous pouvez nous écrire à {contact}."),
        _("Nous vous prions d'agréer, Madame, Monsieur, l'expression de nos salutations distinguées."),
        _("{organisation}"),
    )
    return titre, sujet, corps, variables


_ORGUE = _("Orgue : {orgue}")
_OBJET = _("Objet : {usage}")
_CONSIGNES = _("Consignes : {consignes}")
_BLOC = (_ORGUE, _("Créneau : {creneau}"), _OBJET)

MODELES = {
    "orgue_recue": _modele(
        _("Accusé de réception d'une demande"),
        _("Accusé de réception de votre demande d'orgue"),
        _("Nous accusons réception de votre demande de réservation, dont voici le récapitulatif :"),
        _BLOC,
        (_("Cette demande est à l'étude et ne constitue pas encore une réservation. Notre réponse vous sera adressée par e-mail."),),
        ("orgue", "creneau", "usage"),
    ),
    "orgue_acceptee": _modele(
        _("Demande acceptée"),
        _("Votre demande d'orgue est acceptée"),
        _("Nous avons le plaisir de vous informer que votre demande est acceptée. L'orgue vous est réservé comme suit :"),
        _BLOC,
        (_CONSIGNES,),
        ("orgue", "creneau", "usage", "consignes"),
    ),
    "orgue_reduite": _modele(
        _("Demande acceptée avec des horaires réduits"),
        _("Votre demande d'orgue est acceptée, avec des horaires réduits"),
        _("Nous avons le plaisir de vous informer que votre demande est acceptée, pour une partie seulement du créneau souhaité :"),
        (_ORGUE, _("Créneau accordé : {creneau}"), _("Horaires demandés : {demande}"), _OBJET, _("Motif : {motif}")),
        (_CONSIGNES,),
        ("orgue", "creneau", "demande", "usage", "motif", "consignes"),
    ),
    "orgue_deplacee": _modele(
        _("Réservation modifiée"),
        _("Modification de votre réservation d'orgue"),
        _("Nous vous informons que votre réservation est modifiée. Voici ce qui est désormais prévu :"),
        (_ORGUE, _("Nouveau créneau : {creneau}"), _("Prévu auparavant : {ancien}"), _OBJET),
        (_CONSIGNES,),
        ("orgue", "creneau", "ancien", "usage", "consignes"),
    ),
    "orgue_annulee": _modele(
        _("Créneau annulé"),
        _("Annulation de votre créneau d'orgue"),
        _("Nous sommes au regret de vous informer que le créneau suivant est annulé :"),
        _BLOC,
        (),
        ("orgue", "creneau", "usage"),
    ),
    "orgue_refusee": _modele(
        _("Demande refusée"),
        _("Réponse à votre demande d'orgue"),
        _("Nous vous remercions de votre demande. Nous sommes au regret de ne pouvoir y donner une suite favorable :"),
        (_ORGUE, _("Créneau demandé : {creneau}"), _OBJET, _("Motif : {motif}")),
        (),
        ("orgue", "creneau", "usage", "motif"),
    ),
}


# Actions : chaque e-mail d'un module, réglable (envoyer ou non, demander ou non confirmation) ; rien ne change tant qu'on ne règle pas.
# Les e-mails de compte (code, accès, mot de passe oublié, avertissement) n'en font pas partie : ils partent toujours.
GROUPES = [(_("Orgues"), [c for c in MODELES if c.startswith("orgue_")])]
CONFIRMABLES = ("orgue_acceptee", "orgue_reduite", "orgue_refusee")  # ceux qu'une personne déclenche depuis une page qui peut demander


def action(instance, cle):
    modif = instance.actions_email.get(cle, {}) if isinstance(instance.actions_email, dict) else {}
    return {"envoyer": modif.get("envoyer") is not False, "confirmer": cle in CONFIRMABLES and modif.get("confirmer") is True}


def a_confirmer_envoi(instance, *cles):
    """Vrai si l'un de ces e-mails part après une simple confirmation."""
    return any((a := action(instance, c))["envoyer"] and a["confirmer"] for c in cles)


def permises(cle):
    return (*MODELES[cle][3], *COMMUNES)


def actuel(cle, instance):
    """(sujet, texte) en vigueur : le modèle modifié, ou celui d'origine pour ce qui ne l'est pas."""
    _t, sujet, corps, _v = MODELES[cle]
    modif = instance.emails.get(cle, {})
    return modif.get("sujet") or str(sujet), modif.get("texte") or str(corps)


def variables_inconnues(cle, *chaines):
    return sorted({n for c in chaines for n in VARIABLE.findall(c)} - set(permises(cle)))


def _remplir(ligne, valeurs, html=False):
    sortie = []
    for i, morceau in enumerate(VARIABLE.split(ligne)):
        if i % 2 == 0:
            sortie.append(escape(morceau) if html else morceau)
            continue
        v = valeurs.get(morceau, "")
        if not html:
            sortie.append(v)
        elif morceau == "contact":
            sortie.append(format_html('<a href="mailto:{0}" style="color:inherit">{0}</a>', v))
        else:
            sortie.append(escape(v))
    return mark_safe("".join(sortie))


def _blocs(corps, valeurs):
    """[(encadré, [lignes du modèle])] : lignes à variable vide retirées, paragraphes vidés supprimés.
    L'encadré se décide sur le modèle, avant remplacement."""
    blocs = []
    for paragraphe in re.split(r"\n\s*\n", corps.replace("\r\n", "\n").strip()):
        lignes = [l.strip() for l in paragraphe.split("\n") if l.strip()]
        gardees = [l for l in lignes if all(valeurs.get(n) for n in VARIABLE.findall(l))]
        if gardees:
            blocs.append((all(LIBELLE.match(l) for l in lignes), gardees))
    return blocs


def composer(cle, instance, valeurs):
    """(sujet, texte, blocs) ; les blocs se rendent avec `rendre`."""
    valeurs = {**{k: str(v).strip() for k, v in valeurs.items() if k in permises(cle) and v},
               "contact": instance.orgue_contact, "organisation": instance.intitule}
    valeurs = {k: v for k, v in valeurs.items() if v}
    sujet, corps = actuel(cle, instance)
    sujet = " ".join(VARIABLE.sub(lambda m: valeurs.get(m[1], ""), sujet).split())
    blocs = _blocs(corps, valeurs)
    brut = "\n\n".join("\n".join(_remplir(l, valeurs) for l in lignes) for _e, lignes in blocs)
    affiches = []
    for encadre, lignes in blocs:
        if encadre:
            lignes = [(escape(m[1]), _remplir(m[2], valeurs, True)) for m in map(LIBELLE.match, lignes)]
            lignes = [(libelle, valeur, "\n" in valeur or len(valeur) > 80) for libelle, valeur in lignes]
        else:
            lignes = [_remplir(l, valeurs, True) for l in lignes]
        affiches.append((encadre, lignes))
    return sujet, brut, affiches


def rendre(instance, blocs, sources, bouton=None, cle=None):
    """HTML d'un e-mail. `sources` : adresse de chaque image (« logo », « m<pk> ») ; `bouton` : (libellé, lien) ; `cle` : modèle d'orgue, dont la couleur ne touche que l'encadré du résumé."""
    r = reglages(instance)
    accent = r["accent"] or instance.couleur
    contexte = {
        "blocs": blocs, "organisation": instance.intitule, "logo": sources.get("logo", ""), "couleur": accent, "couleur_etat": r["etats"].get(cle) or accent, "sur_accent": texte_sur(accent),
        "r": r, "bouton": bouton, "liens": [(l["libelle"], l["url"], sources.get(f"m{l['image']}")) for l in r["liens"]],
    }
    if instance.mise_en_page.get("html") and not r["html"]:
        logging.getLogger(__name__).error("HTML libre de l'e-mail « %s » refusé : mise en page visuelle utilisée", cle)
    if r["html"]:
        try:
            contenu = render_to_string("socle/_email_contenu.html", contexte)
            return ('<!DOCTYPE html><html lang="' + get_language() + '"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head><body style="margin:0;padding:0">'
                    + r["html"].replace(MARQUEUR, f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:1.5;color:#1c2424">{contenu}</div>') + "</body></html>")
        except Exception as e:  # secours : mise en page visuelle
            logging.getLogger(__name__).error("HTML libre de l'e-mail « %s » impossible (%s) : mise en page visuelle utilisée", cle, type(e).__name__)
    return render_to_string("socle/email.html", contexte)


class EmailBackend(smtp.EmailBackend):
    """Envoi SMTP avec le serveur réglé en base ; un argument donné l'emporte."""

    def __init__(self, fail_silently=False, **kwargs):
        parametres = ReglageEmail.charger().parametres() | {c: v for c, v in kwargs.items() if v is not None}
        self.autorite = parametres.pop("autorite")
        super().__init__(fail_silently=fail_silently, **parametres)

    @cached_property
    def ssl_context(self):
        contexte = super().ssl_context  # vérifie le certificat et le nom du serveur, avec les autorités du système
        if self.autorite:
            contexte.load_verify_locations(cadata=self.autorite)
        return contexte


def mail_configure():
    """Vrai si l'instance peut envoyer des e-mails ; jamais en démonstration."""
    return ReglageEmail.charger().configure


def pied_texte(r):
    lignes = ([r["pied"]] if r["pied"] else []) + [f"{l['libelle']} : {l['url']}" for l in r["liens"]]
    return "\n\n-- \n" + "\n".join(lignes) if lignes else ""


def _piece(fichier, cid):
    """Image PNG, JPEG ou GIF en pièce jointe en ligne ; autrement (WebP…) None."""
    if not fichier or not fichier.storage.exists(fichier.name):
        return None
    with fichier.open() as f:
        donnees = f.read()
    genre = next((g for g, m in MAGIQUES if donnees.startswith(m)), None)
    if not genre:
        return None
    image = MIMEImage(donnees, genre)
    image.add_header("Content-ID", f"<{cid}>")
    image.add_header("Content-Disposition", "inline", filename=cid)
    return image


def envoyer_message(cle, adresse, sujet, brut, blocs, bouton=None, reply_to=None, instance=None, copier=False):
    """Seul point d'envoi : HTML et texte, images jointes en ligne. Lève OSError si le serveur refuse.
    `instance` : une instance en mémoire (saisie non enregistrée, pour l'essai) ; sinon celle de la base."""
    instance = instance or Instance.objects.get()
    r = reglages(instance)
    copie = instance.copie_debug if copier else ""  # débogage : copie cachée des seuls e-mails d'orgue, jamais ceux de compte (codes, liens)
    message = EmailMultiAlternatives(sujet, brut + pied_texte(r), ReglageEmail.charger().adresse_expediteur, to=[adresse], bcc=[copie] if copie else None, reply_to=reply_to)
    try:
        pieces = {"logo": _piece(instance.logo, "logo")} if r["logo"] != "sans" else {}
        images = ImageMediatheque.objects.filter(pk__in=[l["image"] for l in r["liens"]])
        pieces |= {f"m{i.pk}": _piece(i.fichier, f"m{i.pk}") for i in images}
        pieces = {c: p for c, p in pieces.items() if p}
        html = rendre(instance, blocs, {c: f"cid:{c}" for c in pieces}, bouton, cle)
    except Exception as e:  # sans mise en page, le lien ou le code part quand même ; le log ne dit ni lien, ni code, ni adresse
        logging.getLogger(__name__).error("Mise en page de l'e-mail « %s » impossible (%s)", cle, type(e).__name__)
    else:
        message.mixed_subtype = "related"
        message.attach_alternative(html, "text/html")
        for piece in pieces.values():
            message.attach(piece)
    message.send()
    if copie:
        journaliser(demandeur.get() or _("Application"), _("E-mail copié à l'adresse de débogage"), cle, niveau=Journal.Niveau.INFO)


def _blocs_compte(corps, lien):
    blocs = []
    for i, partie in enumerate(corps.split(lien, 1) if lien else [corps]):
        blocs += [("bouton", [])] if i else []
        blocs += [(False, lignes) for _e, lignes in _blocs(partie, {})]
    return blocs


def envoyer_compte(cle, adresse, sujet, corps, lien="", libelle=""):
    """E-mail de compte : texte non modifiable ; `lien` y est remplacé par le bouton `libelle`, et reste en clair dans le texte."""
    envoyer_message(cle, adresse, sujet, corps, _blocs_compte(corps, lien), (libelle, lien) if lien else None)


def envoyer(cle, adresse, valeurs, langue=""):
    """`langue` : celle du destinataire, sinon celle de l'instance. False sans rien envoyer si l'instance n'a pas de serveur d'e-mails, si l'adresse manque ou en cas d'échec."""
    if not mail_configure() or not adresse:
        return False
    instance = Instance.objects.get()
    if not action(instance, cle)["envoyer"]:
        return False
    try:
        with override(langue or langue_instance()):
            sujet, brut, blocs = composer(cle, instance, valeurs)
            envoyer_message(cle, adresse, sujet, brut, blocs, reply_to=[instance.orgue_contact] if instance.orgue_contact else None, copier=True)
    except OSError as e:
        # Le message d'une erreur SMTP peut citer l'adresse : on n'en garde que le genre.
        logging.getLogger(__name__).error("Envoi de l'e-mail « %s » impossible (%s)", cle, type(e).__name__)
        return False
    return True


def exemple():
    """Valeurs d'exemple des e-mails d'orgue."""
    valeurs = {
        "orgue": _("Grand orgue (église)"), "creneau": _("vendredi 18 décembre 2026, 10:00 – 12:00"),
        "demande": _("09:00 – 12:00"), "ancien": _("jeudi 17 décembre 2026, 10:00 – 12:00"), "usage": _("Concert"), "motif": _("une répétition a lieu avant 10 h."),
        "consignes": _("Merci de prévenir le sacristain à votre arrivée.\nLa clé est à retirer à l'accueil."),
    }
    return {k: str(v) for k, v in valeurs.items()}


def _donnees(fichier):
    """Image en `data:` (l'aperçu est isolé, sans cookie : il ne peut pas aller chercher une image protégée) ; absente ou autre format : ''."""
    if not fichier or not fichier.storage.exists(fichier.name):
        return ""
    with fichier.open() as f:
        donnees = f.read()
    genre = next((g for g, m in MAGIQUES if donnees.startswith(m)), None)
    return f"data:image/{genre};base64,{base64.b64encode(donnees).decode()}" if genre else ""


def apercu(cle, instance):
    """HTML d'un modèle (`cle` : un e-mail d'orgue, ou « code » pour un e-mail de compte avec bouton) rendu avec la mise en page et les textes de `instance`,
    enregistrés ou non, et des valeurs d'exemple. Les images sont en `data:`."""
    contact = instance.orgue_contact or "contact@exemple.org"
    copie = Instance(service=instance.service, nom=instance.nom, couleur=instance.couleur, orgue_contact=contact, emails=instance.emails, mise_en_page=instance.mise_en_page)
    r = reglages(instance)
    sources = {"logo": _donnees(instance.logo) if r["logo"] != "sans" else ""}
    sources |= {f"m{i.pk}": _donnees(i.fichier) for i in ImageMediatheque.objects.filter(pk__in=[l["image"] for l in r["liens"]])}
    if cle == "code":
        lien = "https://exemple.org/verification?code=123456"
        corps = _("Bonjour,\n\nVotre code de vérification : 123456\n\nOu ouvrez ce lien dans le navigateur où vous vous connectez :\n%s\n\nIl est valable 10 minutes.") % lien
        blocs, bouton = _blocs_compte(str(corps), lien), (str(_("Ouvrir la vérification")), lien)
        return rendre(copie, blocs, sources, bouton)
    return rendre(copie, composer(cle, copie, exemple())[2], sources, cle=cle)
