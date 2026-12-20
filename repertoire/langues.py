"""Langues proposées dans la fiche d'un chant : celles de la norme ISO 639-1, et d'autres utiles au chant liturgique.

Un chant peut en avoir plusieurs, enregistrées « Français, Latin » dans l'ordre de cette liste."""

from planning.noms import simple

LANGUES = """
Sans paroles, Abkhaze, Afar, Afrikaans, Akan, Albanais, Alémanique, Allemand, Alsacien, Amharique, Ancien français,
Anglais, Arabe, Aragonais, Araméen, Arménien, Arménien classique, Assamais, Asturien, Avar, Avestique, Aymara, Azéri, Bachkir, Bambara,
Bamiléké, Baoulé, Basque, Bassa, Baya, Bemba, Bengali, Berrichon, Bété, Bichelamar, Biélorusse, Birman, Bosnien, Breton, Bulgare, Cantonais,
Catalan, Chamorro, Chichewa, Chinois, Cinghalais, Comorien, Copte, Coréen, Cornique, Corse, Cree, Créole de Guyane, Créole guadeloupéen,
Créole haïtien, Créole martiniquais, Créole mauricien, Créole réunionnais, Créole seychellois, Croate, Danois, Dioula, Douala, Dzongkha,
Espagnol, Espéranto, Estonien, Éwé, Ewondo, Féroïen, Fidjien, Finnois, Flamand, Fon, Français, Franco-provençal, Frison, Futunien, Gaélique écossais,
Galicien, Gallo, Gallois, Ganda, Géorgien, Grec, Grec ancien, Groenlandais, Guarani, Guèze, Gujarati, Haoussa, Hébreu, Héréro, Hindi,
Hiri motu, Hongrois, Ido, Igbo, Indonésien, Interlingua, Interlingue, Inuktitut, Inupiaq, Irlandais, Islandais, Italien, Japonais,
Javanais, Kabyle, Kannada, Kanouri, Kazakh, Khmer, Kikongo, Kikuyu, Kinyarwanda, Kirghiz, Kirundi, Komi, Kuanyama, Kurde, Lao, Latin,
Letton, Limbourgeois, Lingala, Lituanien, Luba-katanga, Luba-kasaï, Luxembourgeois, Macédonien, Malais, Malayalam, Maldivien, Malgache, Malinké,
Maltais, Mannois, Maori, Marathi, Marquisien, Marshallais, Moldave, Mongol, Mooré, Napolitain, Nauruan, Navajo, Ndébélé du Nord,
Ndébélé du Sud, Ndonga, Néerlandais, Népalais, Norvégien, Norvégien bokmål, Norvégien nynorsk, Nuosu, Occitan, Ojibwé, Oriya, Oromo, Ossète,
Ouïghour, Ourdou, Ouzbek, Pachto, Pali, Pendjabi, Persan, Peul, Picard, Polonais, Portugais, Provençal, Quechua, Romanche, Romani, Roumain,
Russe, Sami du Nord, Samoan, Sango, Sanskrit, Sarde, Serbe, Serbo-croate, Sérère, Sicilien, Sindhi, Slavon, Slovaque, Slovène, Somali, Soninké,
Sotho du Nord, Sotho du Sud, Soundanais, Soussou, Suédois, Swahili, Swati, Syriaque, Tadjik, Tagalog, Tahitien, Tamoul, Tatar, Tchèque,
Tchétchène, Tchouvache, Télougou, Thaï, Tibétain, Tigrigna, Tonguien, Tsonga, Tswana, Turc, Turkmène, Twi, Ukrainien, Venda, Vietnamien, Volapük,
Wallisien, Wallon, Wolof, Xhosa, Yiddish, Yoruba, Zhuang, Zoulou
"""
COURANTES = ["Français", "Italien", "Espagnol", "Anglais", "Allemand", "Néerlandais", "Portugais", "Polonais", "Latin"]  # ordre voulu ; les offices (planning.models.LANGUES) suivront
LANGUES = [" ".join(nom.split()) for nom in LANGUES.split(",")]
LANGUES = COURANTES + sorted((n for n in LANGUES if n not in COURANTES), key=simple)

PAR_NOM = {simple(nom): nom for nom in LANGUES}
