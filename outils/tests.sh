#!/usr/bin/env bash
# Lance les tests dans des conteneurs jetables, séparés de l'instance en service.
set -euo pipefail
cd "$(dirname "$0")/.."
export BASE_MDP=test CLE_SECRETE=test URL_PUBLIQUE=http://localhost:8000 COMPOSE_PROFILES= SMTP_HOTE=
dc() { docker compose -f compose.yaml -f outils/tests.yaml -p "${TESTS_PROJET:-lmp-tests}" "$@"; }
trap 'dc down -v >/dev/null 2>&1' EXIT
dc build -q app
if [ "${1:-}" = "--couverture" ]; then
  shift
  dc run --rm app sh -c "export HOME=/tmp COVERAGE_FILE=/tmp/.coverage && pip install --user -q coverage && python manage.py makemigrations --check --dry-run && python -m coverage run --branch manage.py test $* && python -m coverage report"
else
  dc run --rm app sh -c "python manage.py makemigrations --check --dry-run && python manage.py test $*"
fi
