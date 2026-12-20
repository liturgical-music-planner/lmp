# Générateur d'installation

Page qui produit les fichiers `compose.yaml` et `.env` d'une installation de LMP : <https://setup.liturgicalmusicplanner.org>. Les fichiers sont calculés dans le navigateur, sans serveur ni requête réseau.

Seul `index.html` est mis en ligne. Il contient les styles, le script, le modèle de `compose.yaml` (balise `id="modele"`), les polices et l'icône en URI `data:`. La charte graphique est celle du site.

## Modifier la page

- Après un changement de `../compose.yaml`, recopiez-le dans `index.html`, puis lancez `./verifier.sh`.
- Vérifiez la page : génération des fichiers, champ invalide, largeur de 360 px, thème sombre.
- Pour changer une police, remplacez son contenu dans le `@font-face` (`base64 -w0 police-latin.woff2`) et mettez à jour sa licence.

## Licence

[GNU AGPL, version 3](../LICENSE). Les polices Inter, EB Garamond et JetBrains Mono sont sous SIL Open Font License ([polices/](polices/)).
