"""Langues proposées dans la fiche d'un chant : celles de la norme ISO 639-1, et d'autres utiles au chant liturgique.

Un chant peut en avoir plusieurs, enregistrées « Français, Latin » dans l'ordre de cette liste."""

from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop as N

from planning.noms import simple

LANGUES = [
    N("Sans paroles"), N("Abkhaze"), N("Afar"), N("Afrikaans"), N("Akan"), N("Albanais"), N("Alémanique"), N("Allemand"),
    N("Alsacien"), N("Amharique"), N("Ancien français"), N("Anglais"), N("Arabe"), N("Aragonais"), N("Araméen"), N("Arménien"),
    N("Arménien classique"), N("Assamais"), N("Asturien"), N("Avar"), N("Avestique"), N("Aymara"), N("Azéri"), N("Bachkir"),
    N("Bambara"), N("Bamiléké"), N("Baoulé"), N("Basque"), N("Bassa"), N("Baya"), N("Bemba"), N("Bengali"), N("Berrichon"),
    N("Bété"), N("Bichelamar"), N("Biélorusse"), N("Birman"), N("Bosnien"), N("Breton"), N("Bulgare"), N("Cantonais"),
    N("Catalan"), N("Chamorro"), N("Chichewa"), N("Chinois"), N("Cinghalais"), N("Comorien"), N("Copte"), N("Coréen"),
    N("Cornique"), N("Corse"), N("Cree"), N("Créole de Guyane"), N("Créole guadeloupéen"), N("Créole haïtien"),
    N("Créole martiniquais"), N("Créole mauricien"), N("Créole réunionnais"), N("Créole seychellois"), N("Croate"), N("Danois"),
    N("Dioula"), N("Douala"), N("Dzongkha"), N("Espagnol"), N("Espéranto"), N("Estonien"), N("Éwé"), N("Ewondo"), N("Féroïen"),
    N("Fidjien"), N("Finnois"), N("Flamand"), N("Fon"), N("Français"), N("Franco-provençal"), N("Frison"), N("Futunien"),
    N("Gaélique écossais"), N("Galicien"), N("Gallo"), N("Gallois"), N("Ganda"), N("Géorgien"), N("Grec"), N("Grec ancien"),
    N("Groenlandais"), N("Guarani"), N("Guèze"), N("Gujarati"), N("Haoussa"), N("Hébreu"), N("Héréro"), N("Hindi"),
    N("Hiri motu"), N("Hongrois"), N("Ido"), N("Igbo"), N("Indonésien"), N("Interlingua"), N("Interlingue"), N("Inuktitut"),
    N("Inupiaq"), N("Irlandais"), N("Islandais"), N("Italien"), N("Japonais"), N("Javanais"), N("Kabyle"), N("Kannada"),
    N("Kanouri"), N("Kazakh"), N("Khmer"), N("Kikongo"), N("Kikuyu"), N("Kinyarwanda"), N("Kirghiz"), N("Kirundi"), N("Komi"),
    N("Kuanyama"), N("Kurde"), N("Lao"), N("Latin"), N("Letton"), N("Limbourgeois"), N("Lingala"), N("Lituanien"),
    N("Luba-katanga"), N("Luba-kasaï"), N("Luxembourgeois"), N("Macédonien"), N("Malais"), N("Malayalam"), N("Maldivien"),
    N("Malgache"), N("Malinké"), N("Maltais"), N("Mannois"), N("Maori"), N("Marathi"), N("Marquisien"), N("Marshallais"),
    N("Moldave"), N("Mongol"), N("Mooré"), N("Napolitain"), N("Nauruan"), N("Navajo"), N("Ndébélé du Nord"),
    N("Ndébélé du Sud"), N("Ndonga"), N("Néerlandais"), N("Népalais"), N("Norvégien"), N("Norvégien bokmål"),
    N("Norvégien nynorsk"), N("Nuosu"), N("Occitan"), N("Ojibwé"), N("Oriya"), N("Oromo"), N("Ossète"), N("Ouïghour"),
    N("Ourdou"), N("Ouzbek"), N("Pachto"), N("Pali"), N("Pendjabi"), N("Persan"), N("Peul"), N("Picard"), N("Polonais"),
    N("Portugais"), N("Provençal"), N("Quechua"), N("Romanche"), N("Romani"), N("Roumain"), N("Russe"), N("Sami du Nord"),
    N("Samoan"), N("Sango"), N("Sanskrit"), N("Sarde"), N("Serbe"), N("Serbo-croate"), N("Sérère"), N("Sicilien"), N("Sindhi"),
    N("Slavon"), N("Slovaque"), N("Slovène"), N("Somali"), N("Soninké"), N("Sotho du Nord"), N("Sotho du Sud"), N("Soundanais"),
    N("Soussou"), N("Suédois"), N("Swahili"), N("Swati"), N("Syriaque"), N("Tadjik"), N("Tagalog"), N("Tahitien"), N("Tamoul"),
    N("Tatar"), N("Tchèque"), N("Tchétchène"), N("Tchouvache"), N("Télougou"), N("Thaï"), N("Tibétain"), N("Tigrigna"),
    N("Tonguien"), N("Tsonga"), N("Tswana"), N("Turc"), N("Turkmène"), N("Twi"), N("Ukrainien"), N("Venda"), N("Vietnamien"),
    N("Volapük"), N("Wallisien"), N("Wallon"), N("Wolof"), N("Xhosa"), N("Yiddish"), N("Yoruba"), N("Zhuang"), N("Zoulou"),
]
COURANTES = ["Français", "Italien", "Espagnol", "Anglais", "Allemand", "Néerlandais", "Portugais", "Polonais", "Latin"]  # ordre voulu ; les offices (planning.models.LANGUES) suivront
LANGUES = COURANTES + sorted((n for n in LANGUES if n not in COURANTES), key=simple)

PAR_NOM = {simple(nom): nom for nom in LANGUES}


def choix():
    """(nom français enregistré, nom affiché), les courantes d'abord, puis par ordre alphabétique dans la langue affichée."""
    return [(n, _(n)) for n in COURANTES] + sorted(((n, _(n)) for n in LANGUES if n not in COURANTES), key=lambda c: simple(c[1]))


def afficher(langues):
    """« Français, Latin », tel qu'enregistré, dans la langue affichée."""
    return ", ".join(_(n.strip()) for n in langues.split(",") if n.strip())
