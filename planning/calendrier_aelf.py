"""Calendrier d'AELF, lu jour par jour et comparé à celui de l'application.

Seuls la célébration, son rang et la couleur sont gardés. La lecture se fait hors des pages, un appel par seconde.
Un jour identique est noté tel quel ; un jour différent attend l'accord d'un responsable (`JourAelf.Etat.ATTENTE`).
Ce que l'instance a ajouté, modifié ou supprimé à la main l'emporte toujours (`liturgie.garde`).
Sans réponse d'AELF pour une date, le calcul de l'application reste seul.
"""

import re
import subprocess
import sys
from datetime import timedelta
from time import sleep

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils.timezone import localdate, now

from socle.models import Instance

from . import aelf
from .calendrier_base import EMPREINTE, base, importer, manquantes, nom_francais
from .liturgie import calendrier, calendrier_local, date_dans, garde, par_identifiant, poser
from .models import Celebration, ImportAelf, JourAelf
from .noms import VIDES, simple

Rang, Etat = Celebration.Rang, JourAelf.Etat
PAUSE, REPRISE = 1, 30  # secondes : entre deux appels, puis après un échec
ESSAIS = 3
HORIZON = 400  # jours ; AELF en publie environ 300
ABSENTS = 3  # jours de suite sans réponse : AELF n'a pas encore publié la suite
SILENCE = timedelta(minutes=2)  # au-delà, la lecture a été coupée et peut reprendre

# Mots trop communs pour reconnaître un saint.
COMMUNS = VIDES | set(
    "s ss st ste saint saints sainte saintes bienheureuse bienheureux vierge marie seigneur eglise pretre pretres eveque eveques pape"
    " docteur docteurs martyr martyrs martyre martyres apotre apotres abbe religieux religieuse diacre roi leurs ses compagnons".split()
)
ABREGES = {"S": "Saint", "St": "Saint", "Ste": "Sainte", "Ss": "Saints"}


# Lecture d'une réponse


def mots(nom):
    return set(re.findall(r"[^\W_]+", simple(nom))) - COMMUNS


def propre(nom):
    """« S.Pie X, pape (…) Mémoire » devient « Saint Pie X, pape »."""
    nom = re.sub(r"\([^)]*\)?|\[[^\]]*\]?|\s*\bM[ée]moire\b.*$", "", nom)
    nom = re.sub(r"\b(Ste|St|Ss|S)(?:\.\s*|\s+)(?=[A-ZÀ-Ý])", lambda m: ABREGES[m[1]] + " ", nom)
    return " ".join(nom.split()).strip(" ,.;")[:200]


def interpreter(reponse):
    """(nom, rang, couleur) d'une réponse « informations », ou None si elle n'a pas la forme connue."""
    infos = reponse.get("informations")
    if not isinstance(infos, dict):
        return None
    couleur = simple(aelf.texte(infos.get("couleur")))
    if couleur not in Celebration.Couleur.values:
        return None
    jour, fete, degre, ligne3 = (aelf.texte(infos.get(c)) for c in ("jour_liturgique_nom", "fete", "degre", "ligne3"))
    if "fideles defunts" in simple(jour):
        return propre(jour.split(",")[0]), Rang.DEFUNTS, couleur
    genre = simple(fete)
    if genre.startswith("solennite"):
        return propre(jour), Rang.SOLENNITE, couleur
    if genre == "fete":
        return propre(jour), Rang.FETE_SEIGNEUR if simple(degre) == "fete du seigneur" else Rang.FETE, couleur
    if "memoire" in (genre, simple(ligne3)):  # le nom manque parfois
        return "" if genre == "memoire" else propre(fete), Rang.MEMOIRE, couleur
    return "", "", couleur  # férie, dimanche ; une mémoire facultative ne change pas le jour


def reconnaitre(jour, nom, rang, local, celebrations):
    """Célébration de l'application que désigne ce nom, ou None. Elle peut venir du calendrier de base sans être en base."""
    du_jour = [c for c in [local.celebration, *local.facultatives] if c]
    du_jour += [c for c in [*base().values(), *(c for c in celebrations if not c.cle)] if date_dans(c, jour.year) == jour]
    if not nom:
        return next((c for c in du_jour if c.rang == rang), None)
    voulus = mots(nom)
    if proches := [c for c in du_jour if voulus & mots(nom_francais(c))]:
        return max(proches, key=lambda c: len(voulus & mots(nom_francais(c))))
    # Même nom à une autre date : une fête déplacée.
    memes = [c for c in base().values() if voulus and mots(c.nom) == voulus]
    return memes[0] if len(memes) == 1 else None


@transaction.atomic
def noter(jour, zone, reponse):
    """Garde ce qu'AELF dit de ce jour. Faux si la réponse est inutilisable."""
    if not (lu := interpreter(reponse)):
        return False
    nom, rang, couleur = lu
    ligne = JourAelf(date=jour, zone=zone, etat=Etat.ATTENTE, couleur=couleur)
    if rang:
        celebrations = list(Celebration.objects.all())
        local = calendrier_local(jour, jour, celebrations)[jour]
        reconnue = reconnaitre(jour, nom, rang, local, celebrations)
        if nom or reconnue:
            ligne.nom, ligne.rang = nom or reconnue.nom, rang
        if reconnue:
            ligne.cle = reconnue.cle or ""
            ligne.celebration = reconnue if reconnue.pk else next((c for c in celebrations if c.cle == reconnue.cle), None)
    JourAelf.objects.filter(date=jour).exclude(etat=Etat.APPLIQUE).delete()
    ligne.save()
    trier([ligne])
    return True


# Comparaison


def comparer(lignes):
    """[(ligne, jour actuel, jour selon AELF, gardé à la main)], dans l'ordre des dates."""
    lignes = sorted(lignes, key=lambda x: x.date)
    if not lignes:
        return []
    debut, fin = lignes[0].date, lignes[-1].date
    celebrations = list(Celebration.objects.all())
    connues, local, actuel = par_identifiant(celebrations), calendrier_local(debut, fin, celebrations), calendrier(debut, fin)
    return [(x, actuel[x.date], poser(local[x.date], x, connues), garde(local, x, connues)) for x in lignes]


def resume(j):
    return j.nom, j.couleur, j.celebration.rang if j.celebration else ""


def appliquer(lignes):
    if not lignes:
        return
    with transaction.atomic():
        JourAelf.objects.filter(etat=Etat.APPLIQUE, date__in=[x.date for x in lignes]).delete()
        JourAelf.objects.filter(pk__in=[x.pk for x in lignes]).update(etat=Etat.APPLIQUE)


def trier(lignes=None):
    """Laisse en attente les seules vraies différences. Un jour gardé à la main attend à part, tant que ce changement existe."""
    if lignes is None:
        lignes = JourAelf.objects.filter(etat__in=(Etat.ATTENTE, Etat.GARDE))
    lots = {Etat.APPLIQUE: [], Etat.GARDE: [], Etat.ATTENTE: []}
    for x, avant, apres, garde_ in comparer(lignes):
        lots[Etat.GARDE if garde_ else Etat.APPLIQUE if resume(avant) == resume(apres) else Etat.ATTENTE].append(x)
    appliquer(lots[Etat.APPLIQUE])
    for etat in (Etat.GARDE, Etat.ATTENTE):
        JourAelf.objects.filter(pk__in=[x.pk for x in lots[etat]]).update(etat=etat)


def apercu():
    """Différences à valider, et jours à venir où une modification faite à la main est gardée."""
    trier()  # le calendrier a pu changer depuis la lecture
    venir = JourAelf.objects.filter(etat__in=(Etat.APPLIQUE, Etat.GARDE), date__gte=localdate()).order_by("lu_le")
    venir = comparer({x.date: x for x in venir}.values())  # la dernière lecture de chaque jour
    gardes = [c for c in venir if c[3] and resume(c[1]) != resume(c[2])]
    return comparer(JourAelf.objects.filter(etat=Etat.ATTENTE)), gardes


def ecarter(lignes):
    """« Ignorer » : gardé, pour ne pas le proposer de nouveau chaque jour."""
    with transaction.atomic():
        JourAelf.objects.filter(etat=Etat.ECARTE, date__in=[x.date for x in lignes]).delete()
        JourAelf.objects.filter(pk__in=[x.pk for x in lignes]).update(etat=Etat.ECARTE)


# Mise en avant


def base_vue():
    ImportAelf.charger()
    ImportAelf.objects.update(base_vue=EMPREINTE)


def rappel():
    """Pour le bandeau : « base » (à importer ou à vérifier), « aelf » (différences à valider), ou rien."""
    if settings.DEMO:
        return ""
    if not ImportAelf.objects.filter(base_vue=EMPREINTE).exists():
        return "base"
    return "aelf" if JourAelf.objects.filter(etat=Etat.ATTENTE).exists() else ""


# Lecture en arrière-plan


def mettre_a_jour(cles=None, debut=None, fin=None):
    """Le calendrier de base (tout, ou ces clés) aussitôt, puis AELF en arrière-plan. Renvoie le nombre d'ajouts."""
    n = importer(cles)
    base_vue()
    trier()
    debut = debut or localdate()
    demander(debut, fin or debut + timedelta(days=365))
    transaction.on_commit(lancer_si_du)
    return n


def demander(debut, fin):
    if settings.DEMO:  # rien ne serait lu : la page attendrait sans fin
        return
    ImportAelf.charger()
    ImportAelf.objects.update(debut=debut, fin=fin, demande_le=now(), erreur_le=None, absents=0)


def en_cours(suivi):
    return bool(suivi.battement and suivi.battement > now() - SILENCE)


def est_du():
    if settings.DEMO or settings.AELF_COUPE:
        return False
    suivi = ImportAelf.charger()
    if en_cours(suivi):
        return False
    if suivi.debut:
        return True
    auto = Instance.objects.values_list("aelf_auto", flat=True).get()
    # Avant l'import du calendrier de base, presque chaque jour serait une différence.
    return auto and suivi.auto_le != localdate() and Celebration.objects.exists()


def lancer_si_du():
    """Dans un processus à part, comme les sauvegardes : la page n'attend pas."""
    if est_du():
        subprocess.Popen(
            [sys.executable, str(settings.BASE_DIR / "manage.py"), "import_calendar"], stdin=subprocess.DEVNULL, start_new_session=True
        )


def a_lire(suivi, zone):
    if suivi.debut:
        debut, fin, faites = suivi.debut, suivi.fin, JourAelf.objects.filter(lu_le__gte=suivi.demande_le)
    else:
        debut, fin, faites = localdate(), localdate() + timedelta(days=HORIZON), JourAelf.objects.filter(zone=zone)
    faites = set(faites.filter(date__range=(debut, fin)).values_list("date", flat=True))
    jours = (debut + timedelta(days=n) for n in range((fin - debut).days + 1))
    return [jour for jour in jours if jour not in faites]


def lire_calendrier():
    """Lit ce qui est demandé, puis ce qu'AELF a publié de nouveau. Reprend où une lecture précédente s'est arrêtée."""
    while est_du():
        # Une seule lecture à la fois, même si deux processus partent ensemble.
        libre = ImportAelf.objects.filter(Q(battement=None) | Q(battement__lte=now() - SILENCE))
        if not libre.update(battement=now()):
            return
        reussi = False
        try:
            reussi = passer(ImportAelf.charger())
        finally:
            ImportAelf.objects.update(battement=None)
        if not reussi:
            return


def passer(suivi):
    """Faux si AELF ne répond pas : la suite attend le prochain passage."""
    zone = Instance.objects.get().zone_aelf
    demande = ImportAelf.objects.filter(demande_le=suivi.demande_le)
    jours, absents, de_suite = a_lire(suivi, zone), 0, 0
    for n, jour in enumerate(jours):
        for essai in range(ESSAIS):
            if not demande.update(battement=now()):
                return True  # une autre période vient d'être demandée
            try:
                note = noter(jour, zone, aelf.lire("informations", jour, zone))
                de_suite = 0
                break
            except aelf.Absent:
                note, de_suite = False, de_suite + 1
                break
            except aelf.Injoignable:
                if essai == ESSAIS - 1:
                    demande.update(erreur_le=now())
                    return False
                sleep(REPRISE)
        absents += not note
        if de_suite == ABSENTS:
            absents += len(jours) - n - 1
            break
        sleep(PAUSE)
    if suivi.debut:
        demande.update(debut=None, fin=None, erreur_le=None, absents=absents)
    else:
        demande.update(auto_le=localdate(), erreur_le=None)
    return True


def etat():
    """Pour la page d'import et l'assistant d'installation."""
    suivi = ImportAelf.charger()
    # Tout juste demandée, la lecture n'a pas encore donné signe de vie.
    lancee = suivi.debut and not suivi.erreur_le and suivi.demande_le > now() - SILENCE
    contexte = {"suivi": suivi, "lecture": bool(lancee or en_cours(suivi)), "manquantes": manquantes()}
    contexte["a_valider"] = JourAelf.objects.filter(etat=Etat.ATTENTE).count()
    if suivi.debut:
        contexte["total"] = (suivi.fin - suivi.debut).days + 1
        contexte["lus"] = contexte["total"] - len(a_lire(suivi, ""))
    return contexte
