#!/bin/sh
# Vérifie que la page embarque exactement le compose.yaml de l'application.
# Usage : setup/verifier.sh [compose.yaml] (par défaut : ../compose.yaml)
set -eu
sed -n '/id="modele">$/,/<\/script>/{//!p}' "$(dirname "$0")/index.html" | diff - "${1:-$(dirname "$0")/../compose.yaml}" && echo 'compose.yaml identique'
