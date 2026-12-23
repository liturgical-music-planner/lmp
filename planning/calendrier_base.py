"""Calendrier proposé à l'import : romain général et propre de France.

Rangs, noms et dates contrôlés avec les données publiques de l'AELF (voir « Calendrier liturgique » dans la documentation).
La clé de chaque célébration vient de son nom : renommer une ligne la ferait importer en double.
"""

from functools import lru_cache
from hashlib import sha256

from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop as N

from socle.langues import langue_commune, traductions

from .models import Celebration

RANGS = {"S": "solennite", "FS": "fete_seigneur", "F": "fete", "M": "memoire", "m": "facultative", "D": "defunts"}
COULEURS = {"b": "blanc", "r": "rouge", "v": "violet"}

# Date | rang | couleur | nom. Date : MM-JJ ; P+n = jours après Pâques ; dim MM-JJ = dimanche à partir de cette date.
LIGNES = [
    ("01-01", "S", "b", N("Sainte Marie, Mère de Dieu")),
    ("01-02", "M", "b", N("Saints Basile le Grand et Grégoire de Nazianze, évêques et docteurs de l'Église")),
    ("dim 01-02", "S", "b", N("Épiphanie du Seigneur")),
    ("bapteme", "FS", "b", N("Baptême du Seigneur")),
    ("01-03", "m", "b", N("Saint Nom de Jésus")),
    ("01-03", "m", "b", N("Sainte Geneviève, vierge")),
    ("01-07", "m", "b", N("Saint Raymond de Penyafort, prêtre")),
    ("01-13", "m", "b", N("Saint Hilaire, évêque et docteur de l'Église")),
    ("01-15", "m", "b", N("Saint Remi, évêque")),
    ("01-17", "M", "b", N("Saint Antoine, abbé")),
    ("01-20", "m", "r", N("Saint Fabien, pape et martyr")),
    ("01-20", "m", "r", N("Saint Sébastien, martyr")),
    ("01-21", "M", "r", N("Sainte Agnès, vierge et martyre")),
    ("01-22", "m", "r", N("Saint Vincent, diacre et martyr")),
    ("01-24", "M", "b", N("Saint François de Sales, évêque et docteur de l'Église")),
    ("01-25", "F", "b", N("Conversion de saint Paul, apôtre")),
    ("01-26", "M", "b", N("Saints Timothée et Tite, évêques")),
    ("01-27", "m", "b", N("Sainte Angèle Merici, vierge")),
    ("01-28", "M", "b", N("Saint Thomas d'Aquin, prêtre et docteur de l'Église")),
    ("01-31", "M", "b", N("Saint Jean Bosco, prêtre")),
    ("02-02", "FS", "b", N("Présentation du Seigneur au Temple")),
    ("02-03", "m", "r", N("Saint Blaise, évêque et martyr")),
    ("02-03", "m", "b", N("Saint Anschaire, évêque")),
    ("02-05", "M", "r", N("Sainte Agathe, vierge et martyre")),
    ("02-06", "M", "r", N("Saint Paul Miki et ses compagnons, martyrs")),
    ("02-08", "m", "b", N("Saint Jérôme Émilien")),
    ("02-08", "m", "b", N("Sainte Joséphine Bakhita, vierge")),
    ("02-10", "M", "b", N("Sainte Scholastique, vierge")),
    ("02-11", "m", "b", N("Notre-Dame de Lourdes")),
    ("02-14", "F", "b", N("Saints Cyrille, moine, et Méthode, évêque, patrons de l'Europe")),
    ("02-17", "m", "b", N("Les sept saints fondateurs des Servites de Marie")),
    ("02-18", "m", "b", N("Sainte Bernadette Soubirous, vierge")),
    ("02-21", "m", "b", N("Saint Pierre Damien, évêque et docteur de l'Église")),
    ("02-22", "F", "b", N("Chaire de saint Pierre, apôtre")),
    ("02-23", "M", "r", N("Saint Polycarpe, évêque et martyr")),
    ("02-27", "m", "b", N("Saint Grégoire de Narek, abbé et docteur de l'Église")),
    ("03-04", "m", "b", N("Saint Casimir")),
    ("03-07", "M", "r", N("Saintes Perpétue et Félicité, martyres")),
    ("03-08", "m", "b", N("Saint Jean de Dieu, religieux")),
    ("03-09", "m", "b", N("Sainte Françoise Romaine, religieuse")),
    ("03-17", "m", "b", N("Saint Patrick, évêque")),
    ("03-18", "m", "b", N("Saint Cyrille de Jérusalem, évêque et docteur de l'Église")),
    ("03-19", "S", "b", N("Saint Joseph, époux de la Vierge Marie")),
    ("03-23", "m", "b", N("Saint Turibio de Mogrovejo, évêque")),
    ("apres 03-25", "S", "b", N("Annonciation du Seigneur")),
    ("04-02", "m", "b", N("Saint François de Paule, ermite")),
    ("04-04", "m", "b", N("Saint Isidore, évêque et docteur de l'Église")),
    ("04-05", "m", "b", N("Saint Vincent Ferrier, prêtre")),
    ("04-07", "M", "b", N("Saint Jean-Baptiste de La Salle, prêtre")),
    ("04-11", "M", "r", N("Saint Stanislas, évêque et martyr")),
    ("04-13", "m", "r", N("Saint Martin Ier, pape et martyr")),
    ("04-21", "m", "b", N("Saint Anselme, évêque et docteur de l'Église")),
    ("04-23", "m", "r", N("Saint Georges, martyr")),
    ("04-23", "m", "r", N("Saint Adalbert, évêque et martyr")),
    ("04-24", "m", "r", N("Saint Fidèle de Sigmaringen, prêtre et martyr")),
    ("04-25", "F", "r", N("Saint Marc, évangéliste")),
    ("04-28", "m", "r", N("Saint Pierre Chanel, prêtre et martyr")),
    ("04-28", "m", "b", N("Saint Louis-Marie Grignion de Montfort, prêtre")),
    ("04-29", "F", "b", N("Sainte Catherine de Sienne, vierge et docteur de l'Église, patronne de l'Europe")),
    ("04-30", "m", "b", N("Saint Pie V, pape")),
    ("05-01", "m", "b", N("Saint Joseph, travailleur")),
    ("05-02", "M", "b", N("Saint Athanase, évêque et docteur de l'Église")),
    ("05-03", "F", "r", N("Saints Philippe et Jacques, apôtres")),
    ("P+39", "S", "b", N("Ascension du Seigneur")),
    ("05-09", "m", "b", N("Sainte Louise de Marillac")),
    ("05-10", "m", "b", N("Saint Jean d'Avila, prêtre et docteur de l'Église")),
    ("05-12", "m", "r", N("Saints Nérée et Achille, martyrs")),
    ("05-12", "m", "r", N("Saint Pancrace, martyr")),
    ("05-13", "m", "b", N("Notre-Dame de Fatima")),
    ("05-14", "F", "r", N("Saint Matthias, apôtre")),
    ("05-18", "m", "r", N("Saint Jean Ier, pape et martyr")),
    ("05-19", "m", "b", N("Saint Yves, prêtre")),
    ("05-20", "m", "b", N("Saint Bernardin de Sienne, prêtre")),
    ("05-21", "m", "r", N("Saint Christophe Magallanès, prêtre, et ses compagnons, martyrs")),
    ("05-22", "m", "b", N("Sainte Rita de Cascia, religieuse")),
    ("P+50", "M", "b", N("Bienheureuse Vierge Marie, Mère de l'Église")),
    ("P+56", "S", "b", N("Sainte Trinité")),
    ("P+63", "S", "b", N("Saint Sacrement du Corps et du Sang du Christ")),
    ("P+68", "S", "b", N("Sacré-Cœur de Jésus")),
    ("P+69", "M", "b", N("Cœur immaculé de Marie")),
    ("05-25", "m", "b", N("Saint Bède le Vénérable, prêtre et docteur de l'Église")),
    ("05-25", "m", "b", N("Saint Grégoire VII, pape")),
    ("05-25", "m", "b", N("Sainte Marie-Madeleine de Pazzi, vierge")),
    ("05-26", "M", "b", N("Saint Philippe Néri, prêtre")),
    ("05-27", "m", "b", N("Saint Augustin de Cantorbéry, évêque")),
    ("05-29", "m", "b", N("Saint Paul VI, pape")),
    ("05-30", "M", "b", N("Sainte Jeanne d'Arc, vierge, patronne secondaire de la France")),
    ("05-31", "F", "b", N("Visitation de la Vierge Marie")),
    ("06-01", "M", "r", N("Saint Justin, martyr")),
    ("06-02", "m", "r", N("Saint Pothin, évêque, sainte Blandine, vierge, et leurs compagnons, martyrs")),
    ("06-03", "M", "r", N("Saint Charles Lwanga et ses compagnons, martyrs")),
    ("06-04", "m", "b", N("Sainte Clotilde")),
    ("06-05", "M", "r", N("Saint Boniface, évêque et martyr")),
    ("06-06", "m", "b", N("Saint Norbert, évêque")),
    ("06-09", "m", "b", N("Saint Éphrem, diacre et docteur de l'Église")),
    ("06-11", "M", "r", N("Saint Barnabé, apôtre")),
    ("06-13", "M", "b", N("Saint Antoine de Padoue, prêtre et docteur de l'Église")),
    ("06-19", "m", "b", N("Saint Romuald, abbé")),
    ("06-21", "M", "b", N("Saint Louis de Gonzague, religieux")),
    ("06-22", "m", "b", N("Saint Paulin de Nole, évêque")),
    ("06-22", "m", "r", N("Saints Jean Fisher, évêque, et Thomas More, martyrs")),
    ("06-24", "S", "b", N("Nativité de saint Jean Baptiste")),
    ("06-27", "m", "b", N("Saint Cyrille d'Alexandrie, évêque et docteur de l'Église")),
    ("06-28", "M", "r", N("Saint Irénée, évêque, docteur de l'Église et martyr")),
    ("06-29", "S", "r", N("Saints Pierre et Paul, apôtres")),
    ("06-30", "m", "r", N("Les premiers martyrs de l'Église de Rome")),
    ("07-03", "F", "r", N("Saint Thomas, apôtre")),
    ("07-04", "m", "b", N("Sainte Élisabeth du Portugal")),
    ("07-05", "m", "b", N("Saint Antoine-Marie Zaccaria, prêtre")),
    ("07-06", "m", "r", N("Sainte Maria Goretti, vierge et martyre")),
    ("07-09", "m", "r", N("Saint Augustin Zhao Rong, prêtre, et ses compagnons, martyrs")),
    ("07-11", "F", "b", N("Saint Benoît, abbé, patron de l'Europe")),
    ("07-13", "m", "b", N("Saint Henri")),
    ("07-14", "m", "b", N("Saint Camille de Lellis, prêtre")),
    ("07-15", "M", "b", N("Saint Bonaventure, évêque et docteur de l'Église")),
    ("07-16", "m", "b", N("Notre-Dame du Mont Carmel")),
    ("07-20", "m", "r", N("Saint Apollinaire, évêque et martyr")),
    ("07-21", "m", "b", N("Saint Laurent de Brindisi, prêtre et docteur de l'Église")),
    ("07-22", "F", "b", N("Sainte Marie Madeleine")),
    ("07-23", "F", "b", N("Sainte Brigitte, religieuse, patronne de l'Europe")),
    ("07-24", "m", "b", N("Saint Charbel Makhlouf, prêtre")),
    ("07-25", "F", "r", N("Saint Jacques, apôtre")),
    ("07-26", "M", "b", N("Saints Anne et Joachim, parents de la Vierge Marie")),
    ("07-29", "M", "b", N("Saints Marthe, Marie et Lazare")),
    ("07-30", "m", "b", N("Saint Pierre Chrysologue, évêque et docteur de l'Église")),
    ("07-31", "M", "b", N("Saint Ignace de Loyola, prêtre")),
    ("08-01", "M", "b", N("Saint Alphonse-Marie de Liguori, évêque et docteur de l'Église")),
    ("08-02", "m", "b", N("Saint Eusèbe de Verceil, évêque")),
    ("08-02", "m", "b", N("Saint Pierre-Julien Eymard, prêtre")),
    ("08-04", "M", "b", N("Saint Jean-Marie Vianney, prêtre")),
    ("08-05", "m", "b", N("Dédicace de la basilique Sainte-Marie-Majeure")),
    ("08-06", "FS", "b", N("Transfiguration du Seigneur")),
    ("08-07", "m", "r", N("Saint Sixte II, pape, et ses compagnons, martyrs")),
    ("08-07", "m", "b", N("Saint Gaétan, prêtre")),
    ("08-08", "M", "b", N("Saint Dominique, prêtre")),
    ("08-09", "F", "r", N("Sainte Thérèse-Bénédicte de la Croix, vierge et martyre, patronne de l'Europe")),
    ("08-10", "F", "r", N("Saint Laurent, diacre et martyr")),
    ("08-11", "M", "b", N("Sainte Claire, vierge")),
    ("08-12", "m", "b", N("Sainte Jeanne-Françoise de Chantal, religieuse")),
    ("08-13", "m", "r", N("Saints Pontien, pape, et Hippolyte, prêtre, martyrs")),
    ("08-14", "M", "r", N("Saint Maximilien Kolbe, prêtre et martyr")),
    ("08-15", "S", "b", N("Assomption de la Vierge Marie")),
    ("08-16", "m", "b", N("Saint Étienne de Hongrie")),
    ("08-19", "m", "b", N("Saint Jean Eudes, prêtre")),
    ("08-20", "M", "b", N("Saint Bernard, abbé et docteur de l'Église")),
    ("08-21", "M", "b", N("Saint Pie X, pape")),
    ("08-22", "M", "b", N("Bienheureuse Vierge Marie Reine")),
    ("08-23", "m", "b", N("Sainte Rose de Lima, vierge")),
    ("08-24", "F", "r", N("Saint Barthélemy, apôtre")),
    ("08-25", "M", "b", N("Saint Louis")),
    ("08-26", "m", "b", N("Saint Césaire d'Arles, évêque")),
    ("08-27", "M", "b", N("Sainte Monique")),
    ("08-28", "M", "b", N("Saint Augustin, évêque et docteur de l'Église")),
    ("08-29", "M", "r", N("Martyre de saint Jean Baptiste")),
    ("09-03", "M", "b", N("Saint Grégoire le Grand, pape et docteur de l'Église")),
    ("09-05", "m", "b", N("Sainte Teresa de Calcutta, vierge")),
    ("09-08", "F", "b", N("Nativité de la Vierge Marie")),
    ("09-09", "m", "b", N("Saint Pierre Claver, prêtre")),
    ("09-12", "m", "b", N("Saint Nom de Marie")),
    ("09-13", "M", "b", N("Saint Jean Chrysostome, évêque et docteur de l'Église")),
    ("09-14", "FS", "r", N("La Croix glorieuse")),
    ("09-15", "M", "b", N("Notre-Dame des Douleurs")),
    ("09-16", "M", "r", N("Saints Corneille, pape, et Cyprien, évêque, martyrs")),
    ("09-17", "m", "b", N("Saint Robert Bellarmin, évêque et docteur de l'Église")),
    ("09-17", "m", "b", N("Sainte Hildegarde de Bingen, vierge et docteur de l'Église")),
    ("09-19", "m", "r", N("Saint Janvier, évêque et martyr")),
    ("09-19", "m", "b", N("Notre-Dame de la Salette")),
    ("09-20", "M", "r", N("Saints André Kim Tae-gon, prêtre, Paul Chong Ha-sang et leurs compagnons, martyrs")),
    ("09-21", "F", "r", N("Saint Matthieu, apôtre et évangéliste")),
    ("09-23", "M", "b", N("Saint Pio de Pietrelcina, prêtre")),
    ("09-26", "m", "r", N("Saints Côme et Damien, martyrs")),
    ("09-27", "M", "b", N("Saint Vincent de Paul, prêtre")),
    ("09-28", "m", "r", N("Saint Venceslas, martyr")),
    ("09-28", "m", "r", N("Saint Laurent Ruiz et ses compagnons, martyrs")),
    ("09-29", "F", "b", N("Saints Michel, Gabriel et Raphaël, archanges")),
    ("09-30", "M", "b", N("Saint Jérôme, prêtre et docteur de l'Église")),
    ("10-01", "M", "b", N("Sainte Thérèse de l'Enfant-Jésus, vierge et docteur de l'Église, patronne secondaire de la France")),
    ("10-02", "M", "b", N("Saints anges gardiens")),
    ("10-04", "M", "b", N("Saint François d'Assise")),
    ("10-05", "m", "b", N("Sainte Faustine Kowalska, vierge")),
    ("10-06", "m", "b", N("Saint Bruno, prêtre")),
    ("10-07", "M", "b", N("Notre-Dame du Rosaire")),
    ("10-09", "m", "r", N("Saint Denis, évêque, et ses compagnons, martyrs")),
    ("10-09", "m", "b", N("Saint Jean Léonardi, prêtre")),
    ("10-09", "m", "b", N("Saint John Henry Newman, prêtre et docteur de l'Église")),
    ("10-11", "m", "b", N("Saint Jean XXIII, pape")),
    ("10-14", "m", "r", N("Saint Calliste Ier, pape et martyr")),
    ("10-15", "M", "b", N("Sainte Thérèse d'Avila, vierge et docteur de l'Église")),
    ("10-16", "m", "b", N("Sainte Edwige, religieuse")),
    ("10-16", "m", "b", N("Sainte Marguerite-Marie Alacoque, vierge")),
    ("10-17", "M", "r", N("Saint Ignace d'Antioche, évêque et martyr")),
    ("10-18", "F", "r", N("Saint Luc, évangéliste")),
    ("10-19", "m", "r", N("Saints Jean de Brébeuf et Isaac Jogues, prêtres, et leurs compagnons, martyrs")),
    ("10-19", "m", "b", N("Saint Paul de la Croix, prêtre")),
    ("10-22", "m", "b", N("Saint Jean-Paul II, pape")),
    ("10-23", "m", "b", N("Saint Jean de Capistran, prêtre")),
    ("10-24", "m", "b", N("Saint Antoine-Marie Claret, évêque")),
    ("10-28", "F", "r", N("Saints Simon et Jude, apôtres")),
    ("11-01", "S", "b", N("Tous les Saints")),
    ("11-02", "D", "v", N("Commémoration de tous les fidèles défunts")),
    ("11-03", "m", "b", N("Saint Martin de Porrès, religieux")),
    ("11-04", "M", "b", N("Saint Charles Borromée, évêque")),
    ("11-09", "FS", "b", N("Dédicace de la basilique du Latran")),
    ("11-10", "M", "b", N("Saint Léon le Grand, pape et docteur de l'Église")),
    ("11-11", "M", "b", N("Saint Martin de Tours, évêque")),
    ("11-12", "M", "r", N("Saint Josaphat, évêque et martyr")),
    ("11-15", "m", "b", N("Saint Albert le Grand, évêque et docteur de l'Église")),
    ("11-16", "m", "b", N("Sainte Marguerite d'Écosse")),
    ("11-16", "m", "b", N("Sainte Gertrude, vierge")),
    ("11-17", "M", "b", N("Sainte Élisabeth de Hongrie")),
    ("11-18", "m", "b", N("Dédicace des basiliques de saint Pierre et de saint Paul, apôtres")),
    ("dim 11-20", "S", "b", N("Le Christ, Roi de l'Univers")),
    ("11-21", "M", "b", N("Présentation de la Vierge Marie")),
    ("11-22", "M", "r", N("Sainte Cécile, vierge et martyre")),
    ("11-23", "m", "r", N("Saint Clément Ier, pape et martyr")),
    ("11-23", "m", "b", N("Saint Colomban, abbé")),
    ("11-24", "M", "r", N("Saint André Dung-Lac, prêtre, et ses compagnons, martyrs")),
    ("11-25", "m", "r", N("Sainte Catherine d'Alexandrie, vierge et martyre")),
    ("11-30", "F", "r", N("Saint André, apôtre")),
    ("12-03", "M", "b", N("Saint François Xavier, prêtre")),
    ("12-04", "m", "b", N("Saint Jean de Damas, prêtre et docteur de l'Église")),
    ("12-06", "m", "b", N("Saint Nicolas, évêque")),
    ("12-07", "M", "b", N("Saint Ambroise, évêque et docteur de l'Église")),
    ("12-08", "S", "b", N("Immaculée Conception de la Vierge Marie")),
    ("12-09", "m", "b", N("Saint Juan Diego")),
    ("12-10", "m", "b", N("Notre-Dame de Lorette")),
    ("12-11", "m", "b", N("Saint Damase Ier, pape")),
    ("12-12", "m", "b", N("Notre-Dame de Guadalupe")),
    ("12-13", "M", "r", N("Sainte Lucie, vierge et martyre")),
    ("12-14", "M", "b", N("Saint Jean de la Croix, prêtre et docteur de l'Église")),
    ("12-21", "m", "b", N("Saint Pierre Canisius, prêtre et docteur de l'Église")),
    ("12-23", "m", "b", N("Saint Jean de Kenty, prêtre")),
    ("12-26", "F", "r", N("Saint Étienne, premier martyr")),
    ("12-27", "F", "b", N("Saint Jean, apôtre et évangéliste")),
    ("12-28", "F", "r", N("Les saints Innocents, martyrs")),
    ("12-29", "m", "r", N("Saint Thomas Becket, évêque et martyr")),
    ("12-31", "m", "b", N("Saint Sylvestre Ier, pape")),
    ("famille", "FS", "b", N("La Sainte Famille")),
]


def lire():
    for quand, rang, couleur, nom in LIGNES:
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


TEXTE = "\n%s\n" % "\n".join("|".join(ligne) for ligne in LIGNES)
EMPREINTE = sha256(TEXTE.encode()).hexdigest()  # change avec le jeu de base : l'import est alors proposé de nouveau
CHAMPS = ["rang", "couleur", "regle", "jour", "mois", "decalage"]


@lru_cache(maxsize=1)
def base():
    return {c.cle: c for c in lire()}


def modifiee(celebration):
    """Ajoutée ou changée par l'instance : elle n'est plus telle que le calendrier de base la donne."""
    origine = base().get(celebration.cle)
    if not origine or any(getattr(origine, champ) != getattr(celebration, champ) for champ in CHAMPS):
        return True
    return celebration.nom not in traductions(origine.nom)


def nom_francais(celebration):
    """Pour la comparer à AELF, qui ne parle que français : son nom de base, si l'instance ne l'a pas renommée."""
    origine = base().get(celebration.cle)
    return origine.nom if origine and celebration.nom in traductions(origine.nom) else celebration.nom


@langue_commune()
def manquantes():
    """Nommées dans la langue de l'instance ; `base` et les clés restent en français."""
    connues = set(Celebration.objects.exclude(cle=None).values_list("cle", flat=True))
    liste = [c for c in lire() if c.cle not in connues]
    for c in liste:
        c.nom = _(c.nom)
    return liste


def importer(cles=None):
    """Ajoute ce qui manque (ou seulement ces clés), sans toucher à ce que l'instance a déjà. Renvoie le nombre d'ajouts."""
    return len(Celebration.objects.bulk_create([c for c in manquantes() if cles is None or c.cle in cles]))
