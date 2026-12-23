# Contribuer

- Un problème ou une idée : ouvrez un ticket, sans donnée réelle (noms, adresses, captures d'une instance en service).
- Une correction : une demande par sujet, avec son test.
- Tests (Docker suffit) : `outils/tests.sh`, ou `outils/tests.sh orgues` pour un seul module.
- Code, commentaires et interface sont en français.
- Traductions : corrigez `locale/<langue>/LC_MESSAGES/django.po`. Après un changement de texte dans le code, `outils/traductions.sh` met ces fichiers à jour et les vérifie.
- Une faille de sécurité se signale en privé : voir [SECURITY.md](https://github.com/liturgical-music-planner/lmp/blob/main/SECURITY.md).

## Sélecteur de période

Balise `{% periode vue debut fin precedent suivant %}` (`socle/templatetags/socle.py`, gabarit `socle/_periode.html`), utilisée par le planning, les absences, le calendrier liturgique et l'occupation des orgues. Trois boutons : voisin précédent, période affichée, voisin suivant. Seul celui du milieu est grisé ; il dit « Aujourd'hui », « Cette semaine » ou « Cette année » si la période contient aujourd'hui, sinon son nom, avec alors un lien « Aujourd'hui » à côté. Les filtres de l'adresse sont conservés.

## Licence

Les contributions sont placées sous la licence du projet, [GNU AGPL version 3](LICENSE).
