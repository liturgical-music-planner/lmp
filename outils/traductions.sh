#!/usr/bin/env bash
# Met à jour locale/<langue>/LC_MESSAGES/django.po d'après le code, puis vérifie qu'ils compilent. À lancer après tout changement de texte.
# Une traduction existante est gardée ; un texte nouveau est vide, un texte modifié est marqué « fuzzy » : relire, puis retirer cette marque.
set -euo pipefail
cd "$(dirname "$0")/.."
langues="it es en de nl"
docker build -q -t lmp-traductions . >/dev/null
for l in $langues; do mkdir -p "locale/$l/LC_MESSAGES"; done
docker run --rm -u "$(id -u):$(id -g)" -e CLE_SECRETE=traductions -v "$PWD:/app" lmp-traductions sh -c "
  python manage.py makemessages $(printf -- '-l %s ' $langues) --no-obsolete --add-location file -i 'test*' -i setup -i 'tests_*' -i statiques &&
  for l in $langues; do echo \"\$l : \$(msgfmt --check-format --statistics -o /dev/null locale/\$l/LC_MESSAGES/django.po 2>&1)\"; done"
