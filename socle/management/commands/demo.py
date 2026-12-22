"""Site de démonstration : efface tout puis recrée des données inventées, datées par rapport à aujourd'hui (à lancer chaque nuit)."""

from datetime import date, datetime, time, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils.timezone import localdate, make_aware, now

from orgues.models import Entretien, Facteur, Orgue
from planning.acces import empreinte
from planning.models import Absence, Exterieur, Fonction, GroupeOffice, Lien, Office, Poste, TypeOffice
from repertoire.models import Chant, Moment, Partition, Temps
from socle import sauvegarde
from socle.apps import MAITRE
from socle.demo import CHEF, JETON_EXTERIEUR, MDP, MUSICIEN
from socle.fuseau import fuseau_de_l_instance
from socle.models import Instance, Lieu, Utilisateur


class Command(BaseCommand):
    help = "Site de démonstration seulement : EFFACE TOUTE la base et les fichiers, puis recrée des données inventées."

    def handle(self, **options):
        if not getattr(settings, "DEMO", False):
            raise CommandError("Refusé : ce n'est pas un site de démonstration (réglage DEMO). Lancez cette commande sur l'instance de démonstration seulement.")
        if Utilisateur.objects.exclude(email__iendswith="@exemple.org").exists():
            raise CommandError("Refusé : la base contient un compte hors @exemple.org. Utilisez une base de démonstration séparée.")
        medias = Path(settings.MEDIA_ROOT)
        anciens = [p for p in medias.rglob("*") if p.is_file() and not p.relative_to(medias).parts[0].startswith(sauvegarde.TEMPORAIRE)]
        # Tout ou rien : un échec laisse la démo de la veille intacte.
        with transaction.atomic():
            with connection.cursor() as curseur:
                curseur.execute("SET CONSTRAINTS ALL IMMEDIATE")
                curseur.execute("DROP SCHEMA public CASCADE")
                curseur.execute("CREATE SCHEMA public")
                curseur.execute("SET CONSTRAINTS ALL DEFERRED")
            ContentType.objects.clear_cache()
            call_command("migrate", interactive=False, verbosity=0)  # recrée aussi les données de départ
            creer_donnees()
        for ancien in anciens:
            ancien.unlink(missing_ok=True)
        self.stdout.write("Données de démonstration recréées.")


def heure(jour, h=0, m=0):
    return make_aware(datetime.combine(jour, time(h, m)))


def pdf():
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>", b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>"]
    out, pos = b"%PDF-1.4\n", []
    for n, o in enumerate(objs, 1):
        pos.append(len(out))
        out += b"%d 0 obj\n" % n + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 4\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % p for p in pos)
    return out + b"trailer\n<</Size 4/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % x


@fuseau_de_l_instance()  # après `migrate`, qui recrée l'instance
def creer_donnees():
    aujourdhui = localdate()
    Instance.objects.update(nom="LMP")

    def compte(email, prenom, nom, mdp=None):
        u = Utilisateur(email=email, prenom=prenom, nom=nom, accord_donnees_le=now())
        u.set_password(mdp)  # None : mot de passe inutilisable
        u.save()
        return u

    compte(CHEF, "Camille", "Durand", MDP).groups.add(Group.objects.get(name=MAITRE))
    claire = compte(MUSICIEN, "Claire", "Martin", MDP)
    noms = ["Paul Renaud", "Anne Lebrun", "Marc Olivier", "Hélène Vidal", "Louis Faure", "Jeanne Colin", "Lucie Bernard", "Thomas Petit", "Emma Roux", "Hugo Blanc", "Simon Garcia", "Nina Morel"]
    us = [claire]
    for complet in noms:
        prenom, nom = complet.split()
        us.append(compte(f"{prenom.lower().replace('é', 'e').replace('è', 'e')}@exemple.org", prenom, nom))
    us[4].groups.add(Group.objects.get(name="Organiste"))

    groupes = {"Animateur": us[:4], "Organiste": us[4:7], "Chantre": us[7:11], "Trompettiste": us[11:]}
    fonctions = {}
    for ordre, (nom, personnes) in enumerate(groupes.items(), 1):
        fonctions[nom] = Fonction.objects.get_or_create(nom=nom)[0]
        fonctions[nom].personnes.add(*personnes)
        Fonction.objects.filter(pk=fonctions[nom].pk).update(ordre=ordre)
    ext = Exterieur.objects.create(nom="Organiste de passage", telephone="06 00 00 00 00")
    ext.competences.add(fonctions["Organiste"])

    eglise = Lieu.objects.create(nom="Église principale", adresse="1 place de l’Église")

    def type_office(nom, duree, besoins):
        t, _ = TypeOffice.objects.get_or_create(nom=nom, defaults={"duree": duree, "lieu": eglise})
        t.lieu = eglise
        t.office_aelf = {"Messe": "messes", "Vêpres": "vepres"}.get(nom, "")
        t.save()
        t.regler_besoins({f: besoins.get(f.nom, 0) for f in Fonction.objects.all()})
        return t

    messe = type_office("Messe", 60, {"Animateur": 1, "Organiste": 1})
    vepres = type_office("Vêpres", 45, {"Animateur": 1, "Organiste": 1})
    eucharistique = type_office("Procession eucharistique", 60, {"Chantre": 3, "Organiste": 1, "Trompettiste": 1})
    mariale = type_office("Procession mariale", 60, {"Chantre": 2, "Organiste": 1})

    def office(type_, debut, **champs):
        o = Office.objects.create(type=type_, debut=debut, fin=debut + timedelta(minutes=type_.duree), lieu=eglise, publie=True, **champs)
        o.regler_besoins(type_.besoins())
        return o

    n = 0
    for d in range(1, 77):  # deux semaines passées, deux mois à venir
        jour = aujourdhui + timedelta(days=d - 15)
        immaculee = (jour.month, jour.day) == (12, 8)
        liste = [(messe, 10, 0), (messe, 11, 15), (messe, 17, 30), (mariale, 20 if immaculee else 21, 30 if immaculee else 0)]
        if jour.weekday() == 6 or (jour.month, jour.day) in ((12, 8), (12, 25), (1, 1)):
            liste.append((vepres, 18, 30))
        if jour.weekday() in (2, 5):
            liste.append((eucharistique, 15, 0))
        for t, h, m in liste:
            n += 1
            o = office(t, heure(jour, h, m))
            rangs = {}
            for p in o.poste_set.select_related("fonction").order_by("fonction__nom", "pk"):
                k = rangs[p.fonction.nom] = rangs.get(p.fonction.nom, -1) + 1
                if (n * 7 + k) % 23:  # quelques postes restent à pourvoir
                    g = groupes[p.fonction.nom]
                    Poste.objects.filter(pk=p.pk).update(personne=g[(d + n + k) % len(g)], confirme=(n + k) % 5 > 0)
            if t == mariale and d in (24, 29, 44):
                Office.objects.filter(pk=o.pk).update(annule=True, motif_annulation="travaux")

    noel = date(aujourdhui.year, 12, 24)
    if noel < aujourdhui:
        noel = noel.replace(year=noel.year + 1)
    nuit = office(messe, heure(noel, 23, 30), titre="Messe de la nuit")
    Poste.objects.filter(pk=nuit.poste_set.first().pk).update(personne=None, exterieur=ext, confirme=True)
    Poste.objects.filter(pk=nuit.poste_set.last().pk).update(personne=claire, confirme=True)

    # L'extérieur a toujours des offices proches à voir par son lien.
    for dans in (3, 10, 17):
        Poste.objects.filter(
            office__type=messe, office__debut=heure(aujourdhui + timedelta(days=dans), 10), fonction=fonctions["Organiste"]
        ).update(personne=None, exterieur=ext, confirme=True)
    Lien.objects.create(
        nature=Lien.Nature.EXTERIEUR, exterieur=ext, empreinte=empreinte(JETON_EXTERIEUR), cree=now(), expire=now() + timedelta(days=365)
    )

    siens = Poste.objects.filter(personne=claire)
    siens.update(confirme=True)
    a_confirmer = siens.filter(office__debut__gt=now() + timedelta(days=3), office__annule=False).order_by("office__debut").first()
    Poste.objects.filter(pk=a_confirmer.pk).update(confirme=False)

    def dans(jours):
        return heure(aujourdhui + timedelta(days=jours))

    Absence.objects.create(personne=us[1], debut=dans(26), fin=dans(33), motif="Vacances")
    Absence.objects.create(personne=claire, debut=dans(39), fin=dans(41), etat="validee")

    TypeOffice.objects.filter(nom__startswith="Procession").update(groupe=GroupeOffice.objects.create(nom="Processions"))
    TypeOffice.objects.filter(nom="Vêpres").update(groupe=GroupeOffice.objects.create(nom="Office des heures"))

    chapelle, _ = Lieu.objects.get_or_create(nom="Chapelle Saint-Jean")
    facteur = Facteur.objects.create(nom="Atelier Vasseur", contact="06 00 00 00 00")
    jeux = "Grand orgue\nMontre 8\nBourdon 8\nPrestant 4\nDoublette 2\nPlein-jeu IV\n\nRécit expressif\nGambe 8\nVoix céleste 8\nFlûte 4\nHautbois 8\n\nPédale\nSoubasse 16\nFlûte 8"
    orgues = [
        Orgue.objects.create(
            nom=nom, lieu=lieu, facteur=facteur.nom, composition=jeux, caracteristiques="Traction mécanique. Buffet en chêne, en tribune.",
            historique="Construit en 1884, relevé en 2009.", consignes="La clé est à la sacristie.",
        )
        for nom, lieu in (("Grand orgue", eglise), ("Orgue de chœur", eglise), ("Orgue positif", chapelle))
    ]
    Entretien.objects.create(
        orgue=orgues[0], date=aujourdhui - timedelta(days=40), objet="Accord général", facteur=facteur, prochaine=aujourdhui + timedelta(days=140)
    )

    moments = {m.nom: m for m in Moment.objects.all()}
    temps = {t.saison: t for t in Temps.objects.all()}
    for titre, langue, moment, saison in [
        ("Adeste fideles", "Latin", "Entrée", "noel"),
        ("À toi la gloire", "Français", "Envoi", "paques"),
        ("Ave verum corpus", "Latin", "Communion", ""),
        ("Grand Dieu, nous te bénissons", "Français", "Envoi", ""),
        ("Il est né le divin enfant", "Français", "Entrée", "noel"),
        ("Les anges dans nos campagnes", "Français", "Entrée", "noel"),
        ("O filii et filiae", "Latin", "Envoi", "paques"),
        ("Salve Regina", "Latin", "Envoi", ""),
        ("Tantum ergo", "Latin", "", ""),
        ("Ubi caritas", "Latin", "Offertoire", "careme"),
        ("Veni Creator", "Latin", "Entrée", "paques"),
        ("Venez, divin Messie", "Français", "Entrée", "avent"),
    ]:
        chant = Chant.objects.create(titre=titre, langue=langue)
        if moment in moments:
            chant.moments.set([moments[moment]])
        if saison in temps:
            chant.temps.set([temps[saison]])
        for libelle in ("SATB", "Orgue"):
            Partition.objects.create(chant=chant, pages=1, libelle=libelle, fichier=ContentFile(pdf(), name="p.pdf"))
