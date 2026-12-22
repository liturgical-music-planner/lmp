# Journal des changements

## 0.2.0

**Rupture :** seul le domaine de `URL_PUBLIQUE` est accepté. `localhost`, l'adresse IP ou un autre nom donnent une erreur 400, sauf si `URL_PUBLIQUE` les désigne. Un proxy personnel doit transmettre ce domaine dans l'en-tête `Host` ; avec le proxy fourni, `DOMAINE` doit lui correspondre.

Mise à jour : reprendre le nouveau `compose.yaml` et garder `.env`. Les variables `SMTP_*` et `FUSEAU` sont copiées en base une seule fois, puis ignorées.

Assistant de premier lancement dans le navigateur, protégé par un jeton (`JETON_INSTALLATION` ou journaux du conteneur). Serveur d'e-mails réglé dans Réglages › Serveur d'e-mails, avec essais et mot de passe chiffré. Fuseau horaire réglé dans Réglages › Général. Contrôle de santé du service `app`.

Après la mise à jour, retirer les variables `SMTP_*` de `.env`, puis lancer `docker compose up -d` : la vue d'ensemble le signale tant que `SMTP_MDP` est remplie.

## 0.1.0-beta.2

Mode démonstration (`DEMO=1`) : consultation seulement, aucun e-mail envoyé, comptes d'essai affichés à la connexion, données inventées recréées par `manage.py demo`.

## 0.1.0-beta

Première version publiée : planning des offices et absences, calendrier liturgique, répertoire et partitions, orgues et réservations, annuaire, droits par compte, double authentification, sauvegardes chiffrées.
