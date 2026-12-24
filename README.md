<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/github-banner-dark.png">
  <img alt="LMP — Liturgical Music Planner" src=".github/github-banner-light.png">
</picture>

# Liturgical Music Planner (LMP)

LMP est une application web libre pour organiser la musique liturgique d'une paroisse ou d'un autre lieu de culte. Elle s'installe sur votre propre serveur.

LMP est en version bêta.

[Documentation](https://docs.liturgicalmusicplanner.org) · [Générateur d'installation](https://setup.liturgicalmusicplanner.org) · [Site](https://www.liturgicalmusicplanner.org)

Dépôts liés : [documentation](https://github.com/liturgical-music-planner/docs) et [site web](https://github.com/liturgical-music-planner/website).

## Essayer la démo

Sans rien installer : <https://demo.liturgicalmusicplanner.org>

| Pour voir l'application comme | Adresse e-mail | Mot de passe |
| --- | --- | --- |
| un responsable | `chef@exemple.org` | `un-mot-de-passe-long` |
| une musicienne | `claire@exemple.org` | `un-mot-de-passe-long` |

Pour voir ce que reçoit une personne extérieure, sans compte : [ouvrir son lien d'essai](https://demo.liturgicalmusicplanner.org/planning/access/lien-de-demonstration-d-un-exterieur-0000/).

La démo se consulte seulement : rien ne peut y être modifié et aucun e-mail n'est envoyé. Les noms sont inventés, et les données sont remises à zéro chaque nuit.

## Fonctions

- **Planning** : offices, affectations, absences, calendrier liturgique, liens d'accès, agenda.
- **Répertoire** : chants, partitions, recueils, programmes des offices.
- **Orgues** : fiche de chaque instrument, entretien, signalement des pannes.
- **Comptes** : droits par personne, double authentification, sauvegardes chiffrées, effacement des données.

## En images

Les noms et les données des captures sont inventés.

![Planning de janvier 2027 : une ligne par jour, une colonne par office, les organistes et animateurs en couleur, les postes « À pourvoir » en rouge.](.github/planning.png)

*Planning du mois, avec les postes à pourvoir.*

<img src=".github/planning-mobile.png" width="320" alt="Accueil sur téléphone : le prochain office de la personne, une demande de réponse avec les boutons « Je viens » et « Pas disponible », les sept prochains jours.">

*Sur téléphone : les prochains offices et la réponse aux demandes.*

![Répertoire : liste de chants avec leur moment dans la célébration et leur temps liturgique, recherche et filtres.](.github/repertoire.png)

*Répertoire, filtrable par moment et par temps liturgique.*

![Fiche d'un grand orgue : lieu, facteur, consignes et entretien à prévoir.](.github/orgues.png)

*Fiche d'un orgue.*

## Installation

Docker et Docker Compose sont nécessaires. L'image de l'application est téléchargée, rien n'est à compiler.

1. Générez `compose.yaml` et `.env` avec le [générateur](https://setup.liturgicalmusicplanner.org) et placez-les dans un même dossier. Son code est dans [setup/](setup/).
2. Démarrez :

   ```sh
   docker compose up -d
   ```

3. Ouvrez l'adresse indiquée dans `URL_PUBLIQUE` et suivez l'assistant d'installation : nouvelle instance (compte administrateur, organisation, langue, fuseau horaire) ou restauration d'une sauvegarde. Il demande un jeton : `JETON_INSTALLATION` du fichier `.env` ou, à défaut, celui qu'affiche `docker compose logs app`. Ce jeton vaut un accès au serveur : ne le partagez jamais. L'installation propose ensuite l'assistant de configuration, relançable à tout moment depuis les réglages.

Le premier compte peut aussi être créé avec `docker compose exec app python manage.py create_admin votre@email`.

L'application n'accepte que le domaine de `URL_PUBLIQUE`.

Pour la suite, voir la documentation :

- [Installation avec Docker Compose](https://docs.liturgicalmusicplanner.org/actuelle/installation/docker-compose.html), dont le cas où plus aucun administrateur n'est joignable
- [Configuration du fichier `.env`](https://docs.liturgicalmusicplanner.org/actuelle/installation/configuration.html)
- [Proxy HTTPS](https://docs.liturgicalmusicplanner.org/actuelle/installation/proxy-https.html)
- [Sauvegardes et restauration](https://docs.liturgicalmusicplanner.org/actuelle/installation/sauvegardes.html)
- [Mise à jour](https://docs.liturgicalmusicplanner.org/actuelle/installation/mise-a-jour.html)

Conservez hors du serveur le fichier `.env` et la phrase secrète des sauvegardes. Sans la phrase, les sauvegardes sont illisibles.

## Effacement des données

L'effacement des données personnelles s'active dans Réglages › Données personnelles. Les durées se règlent en mois, 0 pour ne jamais effacer. Pour les signalements, la durée court à partir de la date de règlement ; les signalements non réglés ne sont pas effacés.

L'effacement est lancé à la première visite de chaque jour. Pour une heure fixe, ajoutez à la crontab du serveur, depuis le dossier de `compose.yaml` :

```
30 3 * * * docker compose exec -T app python manage.py erase_data
```

## Contribuer

Les tickets et les corrections sont les bienvenus : voir [CONTRIBUTING.md](CONTRIBUTING.md). Une faille de sécurité se signale en privé : voir [SECURITY.md](SECURITY.md).

Règles sur les droits :

- droits d'une personne = (modèles + droits ajoutés) − droits retirés ; tout est refusé par défaut ;
- personne ne peut donner ou retirer un droit qu'il n'a pas, ni prendre la main sur un compte plus puissant que le sien ;
- un nouveau module déclare ses droits dans `Meta.permissions` de ses modèles et s'ajoute à `MODULES` dans `config/settings.py` ;
- les droits des modèles de départ se règlent comme dans `planning/apps.py`.

## Contact

<contact@liturgicalmusicplanner.org>

## Licence

[GNU AGPL, version 3](LICENSE) seulement. Si vous faites fonctionner une version modifiée pour d'autres personnes, vous devez leur en proposer le code.
