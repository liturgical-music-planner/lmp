"""Calendrier proposé à l'import : romain général et propre de France.

Rangs, noms et dates contrôlés avec les données publiques de l'AELF (voir « Calendrier liturgique » dans la documentation).
La clé de chaque célébration vient de son nom : renommer une ligne la ferait importer en double.
"""

from functools import lru_cache
from hashlib import sha256

from django.utils.text import slugify

from .models import Celebration

RANGS = {"S": "solennite", "FS": "fete_seigneur", "F": "fete", "M": "memoire", "m": "facultative", "D": "defunts"}
COULEURS = {"b": "blanc", "r": "rouge", "v": "violet"}

# Date | rang | couleur | nom. Date : MM-JJ ; P+n = jours après Pâques ; dim MM-JJ = dimanche à partir de cette date.
TEXTE = """
01-01|S|b|Sainte Marie, Mère de Dieu
01-02|M|b|Saints Basile le Grand et Grégoire de Nazianze, évêques et docteurs de l'Église
dim 01-02|S|b|Épiphanie du Seigneur
bapteme|FS|b|Baptême du Seigneur
01-03|m|b|Saint Nom de Jésus
01-03|m|b|Sainte Geneviève, vierge
01-07|m|b|Saint Raymond de Penyafort, prêtre
01-13|m|b|Saint Hilaire, évêque et docteur de l'Église
01-15|m|b|Saint Remi, évêque
01-17|M|b|Saint Antoine, abbé
01-20|m|r|Saint Fabien, pape et martyr
01-20|m|r|Saint Sébastien, martyr
01-21|M|r|Sainte Agnès, vierge et martyre
01-22|m|r|Saint Vincent, diacre et martyr
01-24|M|b|Saint François de Sales, évêque et docteur de l'Église
01-25|F|b|Conversion de saint Paul, apôtre
01-26|M|b|Saints Timothée et Tite, évêques
01-27|m|b|Sainte Angèle Merici, vierge
01-28|M|b|Saint Thomas d'Aquin, prêtre et docteur de l'Église
01-31|M|b|Saint Jean Bosco, prêtre
02-02|FS|b|Présentation du Seigneur au Temple
02-03|m|r|Saint Blaise, évêque et martyr
02-03|m|b|Saint Anschaire, évêque
02-05|M|r|Sainte Agathe, vierge et martyre
02-06|M|r|Saint Paul Miki et ses compagnons, martyrs
02-08|m|b|Saint Jérôme Émilien
02-08|m|b|Sainte Joséphine Bakhita, vierge
02-10|M|b|Sainte Scholastique, vierge
02-11|m|b|Notre-Dame de Lourdes
02-14|F|b|Saints Cyrille, moine, et Méthode, évêque, patrons de l'Europe
02-17|m|b|Les sept saints fondateurs des Servites de Marie
02-18|m|b|Sainte Bernadette Soubirous, vierge
02-21|m|b|Saint Pierre Damien, évêque et docteur de l'Église
02-22|F|b|Chaire de saint Pierre, apôtre
02-23|M|r|Saint Polycarpe, évêque et martyr
02-27|m|b|Saint Grégoire de Narek, abbé et docteur de l'Église
03-04|m|b|Saint Casimir
03-07|M|r|Saintes Perpétue et Félicité, martyres
03-08|m|b|Saint Jean de Dieu, religieux
03-09|m|b|Sainte Françoise Romaine, religieuse
03-17|m|b|Saint Patrick, évêque
03-18|m|b|Saint Cyrille de Jérusalem, évêque et docteur de l'Église
03-19|S|b|Saint Joseph, époux de la Vierge Marie
03-23|m|b|Saint Turibio de Mogrovejo, évêque
apres 03-25|S|b|Annonciation du Seigneur
04-02|m|b|Saint François de Paule, ermite
04-04|m|b|Saint Isidore, évêque et docteur de l'Église
04-05|m|b|Saint Vincent Ferrier, prêtre
04-07|M|b|Saint Jean-Baptiste de La Salle, prêtre
04-11|M|r|Saint Stanislas, évêque et martyr
04-13|m|r|Saint Martin Ier, pape et martyr
04-21|m|b|Saint Anselme, évêque et docteur de l'Église
04-23|m|r|Saint Georges, martyr
04-23|m|r|Saint Adalbert, évêque et martyr
04-24|m|r|Saint Fidèle de Sigmaringen, prêtre et martyr
04-25|F|r|Saint Marc, évangéliste
04-28|m|r|Saint Pierre Chanel, prêtre et martyr
04-28|m|b|Saint Louis-Marie Grignion de Montfort, prêtre
04-29|F|b|Sainte Catherine de Sienne, vierge et docteur de l'Église, patronne de l'Europe
04-30|m|b|Saint Pie V, pape
05-01|m|b|Saint Joseph, travailleur
05-02|M|b|Saint Athanase, évêque et docteur de l'Église
05-03|F|r|Saints Philippe et Jacques, apôtres
P+39|S|b|Ascension du Seigneur
05-09|m|b|Sainte Louise de Marillac
05-10|m|b|Saint Jean d'Avila, prêtre et docteur de l'Église
05-12|m|r|Saints Nérée et Achille, martyrs
05-12|m|r|Saint Pancrace, martyr
05-13|m|b|Notre-Dame de Fatima
05-14|F|r|Saint Matthias, apôtre
05-18|m|r|Saint Jean Ier, pape et martyr
05-19|m|b|Saint Yves, prêtre
05-20|m|b|Saint Bernardin de Sienne, prêtre
05-21|m|r|Saint Christophe Magallanès, prêtre, et ses compagnons, martyrs
05-22|m|b|Sainte Rita de Cascia, religieuse
P+50|M|b|Bienheureuse Vierge Marie, Mère de l'Église
P+56|S|b|Sainte Trinité
P+63|S|b|Saint Sacrement du Corps et du Sang du Christ
P+68|S|b|Sacré-Cœur de Jésus
P+69|M|b|Cœur immaculé de Marie
05-25|m|b|Saint Bède le Vénérable, prêtre et docteur de l'Église
05-25|m|b|Saint Grégoire VII, pape
05-25|m|b|Sainte Marie-Madeleine de Pazzi, vierge
05-26|M|b|Saint Philippe Néri, prêtre
05-27|m|b|Saint Augustin de Cantorbéry, évêque
05-29|m|b|Saint Paul VI, pape
05-30|M|b|Sainte Jeanne d'Arc, vierge, patronne secondaire de la France
05-31|F|b|Visitation de la Vierge Marie
06-01|M|r|Saint Justin, martyr
06-02|m|r|Saint Pothin, évêque, sainte Blandine, vierge, et leurs compagnons, martyrs
06-03|M|r|Saint Charles Lwanga et ses compagnons, martyrs
06-04|m|b|Sainte Clotilde
06-05|M|r|Saint Boniface, évêque et martyr
06-06|m|b|Saint Norbert, évêque
06-09|m|b|Saint Éphrem, diacre et docteur de l'Église
06-11|M|r|Saint Barnabé, apôtre
06-13|M|b|Saint Antoine de Padoue, prêtre et docteur de l'Église
06-19|m|b|Saint Romuald, abbé
06-21|M|b|Saint Louis de Gonzague, religieux
06-22|m|b|Saint Paulin de Nole, évêque
06-22|m|r|Saints Jean Fisher, évêque, et Thomas More, martyrs
06-24|S|b|Nativité de saint Jean Baptiste
06-27|m|b|Saint Cyrille d'Alexandrie, évêque et docteur de l'Église
06-28|M|r|Saint Irénée, évêque, docteur de l'Église et martyr
06-29|S|r|Saints Pierre et Paul, apôtres
06-30|m|r|Les premiers martyrs de l'Église de Rome
07-03|F|r|Saint Thomas, apôtre
07-04|m|b|Sainte Élisabeth du Portugal
07-05|m|b|Saint Antoine-Marie Zaccaria, prêtre
07-06|m|r|Sainte Maria Goretti, vierge et martyre
07-09|m|r|Saint Augustin Zhao Rong, prêtre, et ses compagnons, martyrs
07-11|F|b|Saint Benoît, abbé, patron de l'Europe
07-13|m|b|Saint Henri
07-14|m|b|Saint Camille de Lellis, prêtre
07-15|M|b|Saint Bonaventure, évêque et docteur de l'Église
07-16|m|b|Notre-Dame du Mont Carmel
07-20|m|r|Saint Apollinaire, évêque et martyr
07-21|m|b|Saint Laurent de Brindisi, prêtre et docteur de l'Église
07-22|F|b|Sainte Marie Madeleine
07-23|F|b|Sainte Brigitte, religieuse, patronne de l'Europe
07-24|m|b|Saint Charbel Makhlouf, prêtre
07-25|F|r|Saint Jacques, apôtre
07-26|M|b|Saints Anne et Joachim, parents de la Vierge Marie
07-29|M|b|Saints Marthe, Marie et Lazare
07-30|m|b|Saint Pierre Chrysologue, évêque et docteur de l'Église
07-31|M|b|Saint Ignace de Loyola, prêtre
08-01|M|b|Saint Alphonse-Marie de Liguori, évêque et docteur de l'Église
08-02|m|b|Saint Eusèbe de Verceil, évêque
08-02|m|b|Saint Pierre-Julien Eymard, prêtre
08-04|M|b|Saint Jean-Marie Vianney, prêtre
08-05|m|b|Dédicace de la basilique Sainte-Marie-Majeure
08-06|FS|b|Transfiguration du Seigneur
08-07|m|r|Saint Sixte II, pape, et ses compagnons, martyrs
08-07|m|b|Saint Gaétan, prêtre
08-08|M|b|Saint Dominique, prêtre
08-09|F|r|Sainte Thérèse-Bénédicte de la Croix, vierge et martyre, patronne de l'Europe
08-10|F|r|Saint Laurent, diacre et martyr
08-11|M|b|Sainte Claire, vierge
08-12|m|b|Sainte Jeanne-Françoise de Chantal, religieuse
08-13|m|r|Saints Pontien, pape, et Hippolyte, prêtre, martyrs
08-14|M|r|Saint Maximilien Kolbe, prêtre et martyr
08-15|S|b|Assomption de la Vierge Marie
08-16|m|b|Saint Étienne de Hongrie
08-19|m|b|Saint Jean Eudes, prêtre
08-20|M|b|Saint Bernard, abbé et docteur de l'Église
08-21|M|b|Saint Pie X, pape
08-22|M|b|Bienheureuse Vierge Marie Reine
08-23|m|b|Sainte Rose de Lima, vierge
08-24|F|r|Saint Barthélemy, apôtre
08-25|M|b|Saint Louis
08-26|m|b|Saint Césaire d'Arles, évêque
08-27|M|b|Sainte Monique
08-28|M|b|Saint Augustin, évêque et docteur de l'Église
08-29|M|r|Martyre de saint Jean Baptiste
09-03|M|b|Saint Grégoire le Grand, pape et docteur de l'Église
09-05|m|b|Sainte Teresa de Calcutta, vierge
09-08|F|b|Nativité de la Vierge Marie
09-09|m|b|Saint Pierre Claver, prêtre
09-12|m|b|Saint Nom de Marie
09-13|M|b|Saint Jean Chrysostome, évêque et docteur de l'Église
09-14|FS|r|La Croix glorieuse
09-15|M|b|Notre-Dame des Douleurs
09-16|M|r|Saints Corneille, pape, et Cyprien, évêque, martyrs
09-17|m|b|Saint Robert Bellarmin, évêque et docteur de l'Église
09-17|m|b|Sainte Hildegarde de Bingen, vierge et docteur de l'Église
09-19|m|r|Saint Janvier, évêque et martyr
09-19|m|b|Notre-Dame de la Salette
09-20|M|r|Saints André Kim Tae-gon, prêtre, Paul Chong Ha-sang et leurs compagnons, martyrs
09-21|F|r|Saint Matthieu, apôtre et évangéliste
09-23|M|b|Saint Pio de Pietrelcina, prêtre
09-26|m|r|Saints Côme et Damien, martyrs
09-27|M|b|Saint Vincent de Paul, prêtre
09-28|m|r|Saint Venceslas, martyr
09-28|m|r|Saint Laurent Ruiz et ses compagnons, martyrs
09-29|F|b|Saints Michel, Gabriel et Raphaël, archanges
09-30|M|b|Saint Jérôme, prêtre et docteur de l'Église
10-01|M|b|Sainte Thérèse de l'Enfant-Jésus, vierge et docteur de l'Église, patronne secondaire de la France
10-02|M|b|Saints anges gardiens
10-04|M|b|Saint François d'Assise
10-05|m|b|Sainte Faustine Kowalska, vierge
10-06|m|b|Saint Bruno, prêtre
10-07|M|b|Notre-Dame du Rosaire
10-09|m|r|Saint Denis, évêque, et ses compagnons, martyrs
10-09|m|b|Saint Jean Léonardi, prêtre
10-09|m|b|Saint John Henry Newman, prêtre et docteur de l'Église
10-11|m|b|Saint Jean XXIII, pape
10-14|m|r|Saint Calliste Ier, pape et martyr
10-15|M|b|Sainte Thérèse d'Avila, vierge et docteur de l'Église
10-16|m|b|Sainte Edwige, religieuse
10-16|m|b|Sainte Marguerite-Marie Alacoque, vierge
10-17|M|r|Saint Ignace d'Antioche, évêque et martyr
10-18|F|r|Saint Luc, évangéliste
10-19|m|r|Saints Jean de Brébeuf et Isaac Jogues, prêtres, et leurs compagnons, martyrs
10-19|m|b|Saint Paul de la Croix, prêtre
10-22|m|b|Saint Jean-Paul II, pape
10-23|m|b|Saint Jean de Capistran, prêtre
10-24|m|b|Saint Antoine-Marie Claret, évêque
10-28|F|r|Saints Simon et Jude, apôtres
11-01|S|b|Tous les Saints
11-02|D|v|Commémoration de tous les fidèles défunts
11-03|m|b|Saint Martin de Porrès, religieux
11-04|M|b|Saint Charles Borromée, évêque
11-09|FS|b|Dédicace de la basilique du Latran
11-10|M|b|Saint Léon le Grand, pape et docteur de l'Église
11-11|M|b|Saint Martin de Tours, évêque
11-12|M|r|Saint Josaphat, évêque et martyr
11-15|m|b|Saint Albert le Grand, évêque et docteur de l'Église
11-16|m|b|Sainte Marguerite d'Écosse
11-16|m|b|Sainte Gertrude, vierge
11-17|M|b|Sainte Élisabeth de Hongrie
11-18|m|b|Dédicace des basiliques de saint Pierre et de saint Paul, apôtres
dim 11-20|S|b|Le Christ, Roi de l'Univers
11-21|M|b|Présentation de la Vierge Marie
11-22|M|r|Sainte Cécile, vierge et martyre
11-23|m|r|Saint Clément Ier, pape et martyr
11-23|m|b|Saint Colomban, abbé
11-24|M|r|Saint André Dung-Lac, prêtre, et ses compagnons, martyrs
11-25|m|r|Sainte Catherine d'Alexandrie, vierge et martyre
11-30|F|r|Saint André, apôtre
12-03|M|b|Saint François Xavier, prêtre
12-04|m|b|Saint Jean de Damas, prêtre et docteur de l'Église
12-06|m|b|Saint Nicolas, évêque
12-07|M|b|Saint Ambroise, évêque et docteur de l'Église
12-08|S|b|Immaculée Conception de la Vierge Marie
12-09|m|b|Saint Juan Diego
12-10|m|b|Notre-Dame de Lorette
12-11|m|b|Saint Damase Ier, pape
12-12|m|b|Notre-Dame de Guadalupe
12-13|M|r|Sainte Lucie, vierge et martyre
12-14|M|b|Saint Jean de la Croix, prêtre et docteur de l'Église
12-21|m|b|Saint Pierre Canisius, prêtre et docteur de l'Église
12-23|m|b|Saint Jean de Kenty, prêtre
12-26|F|r|Saint Étienne, premier martyr
12-27|F|b|Saint Jean, apôtre et évangéliste
12-28|F|r|Les saints Innocents, martyrs
12-29|m|r|Saint Thomas Becket, évêque et martyr
12-31|m|b|Saint Sylvestre Ier, pape
famille|FS|b|La Sainte Famille
"""


def lire():
    for ligne in TEXTE.strip().splitlines():
        quand, rang, couleur, nom = ligne.split("|")
        celebration = Celebration(nom=nom, rang=RANGS[rang], couleur=COULEURS[couleur], cle=slugify(nom))
        regle, _espace, jour = quand.rpartition(" ")
        if quand.startswith("P"):
            celebration.regle, celebration.decalage = "paques", int(quand[1:])
        elif quand in ("bapteme", "famille"):
            celebration.regle = quand
        else:
            celebration.regle = {"": "fixe", "dim": "dimanche", "apres": "fixe_apres"}[regle]
            celebration.mois, celebration.jour = map(int, jour.split("-"))
        yield celebration


EMPREINTE = sha256(TEXTE.encode()).hexdigest()  # change avec le jeu de base : l'import est alors proposé de nouveau
CHAMPS = ["nom", "rang", "couleur", "regle", "jour", "mois", "decalage"]


@lru_cache(maxsize=1)
def base():
    return {c.cle: c for c in lire()}


def modifiee(celebration):
    """Ajoutée ou changée par l'instance : elle n'est plus telle que le calendrier de base la donne."""
    origine = base().get(celebration.cle)
    return not origine or any(getattr(origine, champ) != getattr(celebration, champ) for champ in CHAMPS)


def manquantes():
    connues = set(Celebration.objects.exclude(cle=None).values_list("cle", flat=True))
    return [c for c in lire() if c.cle not in connues]


def importer(cles=None):
    """Ajoute ce qui manque (ou seulement ces clés), sans toucher à ce que l'instance a déjà. Renvoie le nombre d'ajouts."""
    return len(Celebration.objects.bulk_create([c for c in manquantes() if cles is None or c.cle in cles]))
