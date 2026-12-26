# Journal des changements

## 0.2.0

Écran des rôles : attribution sur une période, en grille ou par personne, avec alertes ; « Prévenir » envoie un seul récapitulatif par personne.

Préparer les programmes : un écran pour les réunions (un office, liste ou tableau), aides au choix, messe entière, notes de réunion et publication groupée.

**Rupture :** seul le domaine de `URL_PUBLIQUE` est accepté. `localhost`, l'adresse IP ou un autre nom donnent une erreur 400, sauf si `URL_PUBLIQUE` les désigne. Un proxy personnel doit transmettre ce domaine dans l'en-tête `Host` ; avec le proxy fourni, `DOMAINE` doit lui correspondre.

**Rupture : tâches planifiées à modifier.** Les commandes de gestion et leurs options changent de nom, et les anciens noms ne fonctionnent plus. Corriger la crontab du serveur et les scripts :

| Ancien | Nouveau |
| --- | --- |
| `sauvegarder` | `backup` |
| `sauvegarder --si-due` | `backup --if-due` |
| `sauvegarder --demarrage` | `backup --startup` |
| `sauvegarder --nouvelle-phrase` | `backup --new-passphrase` |
| `restaurer` | `restore` |
| `restaurer --emplacement` | `restore --destination` |
| `creer_responsable` | `create_admin` |
| `creer_responsable --prenom --nom` | `create_admin --first-name --last-name` |
| `creer_responsable --retirer-double-auth` | `create_admin --remove-two-factor` |
| `effacer_donnees` | `erase_data` |
| `doublons_email` | `duplicate_emails` |

La commande `demo` ne change pas.

Mise à jour : reprendre le nouveau `compose.yaml` et garder `.env`. Les variables `SMTP_*` et `FUSEAU` sont copiées en base une seule fois, puis ignorées.

Nouvelles installations : l'application se connecte à PostgreSQL avec un compte sans droit d'administration. Les installations existantes gardent leur compte actuel, sans rien à faire.

Assistant de configuration (administrateur), proposé à la fin de l'installation et dans les réglages : des questions sur les habitudes de la paroisse (identité, lieux, postes, offices de la semaine, planning, répertoire, orgues, calendrier, données personnelles). Rien n'est enregistré avant le récapitulatif, rien n'est supprimé, et on peut le relancer.

Assistant de premier lancement : plein écran, une question par écran, réduit au compte administrateur, au nom de l'organisation, à la langue et au fuseau horaire. Le serveur d'e-mails et le calendrier liturgique se règlent ensuite, dans l'application.

Assistant de premier lancement : « Restaurer une sauvegarde » envoie un fichier de sauvegarde (2 Go au plus) depuis le navigateur, tant qu'aucun compte n'existe et avec le jeton d'installation. Si la restauration échoue, l'instance redevient neuve. Pour un fichier plus gros, ou si le proxy limite la taille des envois, la commande `restore` reste disponible.

Assistant de premier lancement dans le navigateur, protégé par un jeton (`JETON_INSTALLATION` ou journaux du conteneur). Serveur d'e-mails réglé dans Réglages › Serveur d'e-mails, avec essais et mot de passe chiffré. Fuseau horaire réglé dans Réglages › Langue et calendrier. Contrôle de santé du service `app`.

Après la mise à jour, retirer les variables `SMTP_*` de `.env`, puis lancer `docker compose up -d` : la vue d'ensemble le signale tant que `SMTP_MDP` est remplie.

Sauvegardes : plusieurs emplacements à la fois (dossier du serveur, Nextcloud, WebDAV, kDrive, pCloud, stockage compatible S3, Dropbox, Google Drive), ajout par étapes avec essai avant enregistrement, dossier au choix (`lmp-backup` proposé). Nextcloud, Dropbox et Google Drive se connectent sur leur page, sans mot de passe à saisir ici ; pour Dropbox et Google Drive, chaque établissement crée sa propre application (voir la documentation). La destination actuelle est reprise. Elles partent sans visite (vérification chaque heure ; après un échec, nouvel essai au bout de 6 heures, au plus un avis par jour). `DOSSIER_HOTE_SAUVEGARDES` choisit le dossier du serveur, à rendre inscriptible : `docker compose run --rm --no-deps -u root app chown app /sauvegardes`.

Phrase secrète des sauvegardes : la page la génère et l'affiche avec un bouton « Copier », il n'y a plus rien à saisir. Elle est unique et vaut pour tous les emplacements.

Restauration : option `--destination`, terminal obligatoire (pas de `-T`), anciens fichiers gardés jusqu'à la réussite. Réglages › Sauvegardes affiche la commande à copier pour chaque sauvegarde. Les envois de sauvegardes sont ensuite suspendus jusqu'à « Reprendre les envois » dans Réglages › Sauvegardes, pour qu'une copie d'essai ne touche pas aux sauvegardes de la vraie instance.

Données des demandes d'orgue : l'e-mail, le téléphone et la note d'une demande acceptée sont comptés depuis la dernière réservation acceptée de la même adresse (formulaire public, sans tenir compte de la casse). Un groupe qui revient garde ses coordonnées. Les demandes refusées, sans réponse ou marquées « n'a pas eu lieu » ne prolongent rien. Le nom (12 mois par défaut) suit la même règle : il se compte depuis la dernière réservation acceptée de la même adresse. Comme l'e-mail est effacé avant le nom, une empreinte de l'adresse, calculée avec la clé secrète, relie les demandes ; elle ne redonne pas l'adresse et s'efface avec le nom. La mise à jour la calcule pour les demandes qui ont encore leur e-mail ; les autres se comptent seules. Changer la clé secrète rompt le lien avec les demandes antérieures. La précision, la note et la note après coup s'effacent demande par demande, au même délai que le nom, même si le groupe revient ; les anciennes notes après coup sont concernées. Le journal des modifications n'affiche plus les valeurs du nom du groupe, de la précision, de la note et de la note après coup, seulement qu'elles ont changé ; les lignes déjà écrites restent jusqu'à leur expiration.

Vérifications des réglages : « effacement automatique non activé » devient un avertissement ; l'avis « HSTS éteint » est supprimé, le HTTPS étant assuré par le proxy. HSTS se règle au besoin sur le proxy ou dans `.env`.

Offices en plusieurs langues : l'option se règle dans Réglages › Langue et calendrier, avec la langue unique des offices quand elle est éteinte. Elle reste allumée après une mise à jour et est éteinte sur une nouvelle installation. Les langues déjà notées sont gardées. Allumer l'option donne la langue unique aux types d'office qui n'en ont aucune.

Programme des chants : un moment peut reprendre la partition d'un autre, par exemple l'acclamation celle du psaume. Cela se règle sur le moment (« reprend la partition de »), est proposé dans les programmes et se modifie à chaque ligne. Le PDF n'imprime la page qu'une fois ; de même quand deux chants ont les mêmes pages d'un recueil. Une nouvelle installation relie l'acclamation au psaume ; après une mise à jour, c'est à régler soi-même.

Programme en PDF : un programme fait hors de l'application peut être envoyé pour un office, en un seul PDF, par les personnes qui composent les programmes. Il masque le programme saisi, qui revient quand le PDF est retiré. Il est visible dès l'envoi par les personnes connectées qui ont accès à l'office et par les extérieurs affectés, avec leur lien ; jamais sans l'un des deux.

Lectures d'AELF : un bouton « Lectures », sur la page d'un office et de son programme, affiche les textes de la messe ou de l'office du jour. Ils sont lus sur le site d'AELF à la demande, pour les comptes connectés seulement (jamais par un lien privé), sans être enregistrés ni repris dans les PDF. L'application choisit la célébration d'après l'heure et la célébration de l'office, et on peut en changer. Chaque type d'office indique son « office AELF » ; la mise à jour le remplit pour les types dont le nom commence par messe, laudes, vêpres, complies… La zone (France par défaut) se règle dans Réglages › Langue et calendrier. Le serveur doit pouvoir joindre `api.aelf.org`.

Calendrier liturgique comparé à AELF : dans Calendrier liturgique › Célébrations à régler, « Importer ou vérifier le calendrier » lit une période (un an au plus) et montre les différences ; seules celles que vous cochez sont appliquées. Vos ajouts, modifications et suppressions l'emportent toujours ; si vous les retirez, la version d'AELF attend votre accord, et les célébrations choisies sur les offices sont gardées. Seuls le nom, le rang et la couleur sont enregistrés, jamais un texte. L'application lit aussi chaque jour les dates nouvelles, sans rien changer sans accord ; cela se désactive dans Réglages › Langue et calendrier. Sans réponse d'AELF, le calendrier calculé reste affiché. Un bandeau propose l'aperçu après l'installation ou quand le calendrier de base change, et l'assistant de configuration propose de l'importer.

Nouvelle version disponible : Réglages › Vue d'ensemble affiche la version installée et, s'il y en a une plus récente, ses nouveautés et les commandes à copier pour mettre à jour. L'application lit pour cela, une fois par jour, la liste publique des versions sur GitHub, sans envoyer de données de l'instance ; un administrateur peut l'arrêter dans Réglages › Nouvelles versions. Rien ne s'installe tout seul. Les versions alpha et bêta ne sont proposées qu'à une instance qui en utilise déjà une.

Erreurs en ligne de commande et au démarrage : elles disent quoi faire et où (fichier, variable, commande ou page).

Les liens d'aide de l'application ouvrent la documentation de sa version (0.2).

Le générateur d'installation ne demande plus le serveur d'e-mails ni le fuseau horaire : ils se règlent dans l'application.

Réservations d'orgue saisies par la gestion pour un nom tapé : elles suivent les mêmes durées d'effacement que les demandes du formulaire public, et les deux se comptent ensemble pour une même adresse e-mail. Celles d'un compte, d'un extérieur enregistré ou d'un entretien ne changent pas. S'il en existe à la mise à jour, l'effacement automatique des demandes d'orgue s'arrête jusqu'à ce que vous vérifiiez l'aperçu et l'activiez de nouveau dans Réglages › Données personnelles. Nouveau bouton « Effacer ce demandeur », pour la gestion des orgues : il liste les réservations de la même adresse e-mail, toutes cochées, et efface les données personnelles de celles qui restent cochées ; les créneaux restent. L'effacement du nom, automatique ou non, le retire aussi des signalements rattachés et des anciennes notifications ; les nouvelles notifications de demande publique ne le contiennent plus.

Langue de l'application : français, italien, espagnol, anglais, allemand ou néerlandais. L'administrateur la choisit dans l'assistant de premier lancement ou dans Réglages › Langue et calendrier, et chacun peut en changer dans son profil. Les pages sans connexion et les liens privés suivent la langue du navigateur ; notifications et e-mails partent dans celle du destinataire. À l'installation, les données de départ (moments, fonctions, types d'office, modèles de droits, calendrier) sont créées dans la langue choisie ; une instance existante garde ses noms. Les textes d'AELF restent en français. Traductions automatiques, corrections bienvenues.

Réglages : « Tester la connexion » du serveur d'e-mails distingue, sans envoyer de message, la réussite (vert), l'échec d'authentification (orange) et l'échec de connexion (rouge). Un certificat d'autorité peut y être ajouté, pour un serveur interne ; le chiffrement est alors obligatoire et la vérification reste active. La vue d'ensemble a un bouton « Actualiser » pour les avertissements. La version installée propose de choisir le canal suivi (stable, bêta, alpha), qui ne change que les annonces. Durées de conservation : titres courts, détail dans une bulle d'aide. Les renvois à la documentation sont des liens.

Planning et programme : calendrier de base et comparaison avec AELF réunis, avec une barre de progression. Les références des lectures sont enregistrées (jamais les textes) et s'affichent dans le bloc « Lectures ». La langue du type est seulement précochée à la création d'un office. Un groupe peut être créé en modifiant un type. Boutons du programme réorganisés, feuille de chants et programme tenant autant que possible sur une page. Ajout au sommaire d'un recueil pour une célébration : le temps liturgique est rempli tout seul. Les fiches d'office et de recueil s'impriment sans boutons ni formulaires.

Actions en masse : dans la vue mois, « Sélectionner » permet d'affecter quelqu'un à plusieurs offices (séries comprises) ou d'en supprimer plusieurs, après un aperçu. Les absences validées sont exclues.

Répertoire : export filtrable en un fichier zip, réimportable sur une autre instance sans rien écraser ; l'historique des imports permet d'en supprimer un avec son contenu. Paroles relevées depuis les partitions, scans compris (OCR), à relire avant d'enregistrer. L'image de l'application grossit d'environ 130 Mo.

Réglages › Assistants connectés (MCP) : connecteur MCP, qui permet à un assistant de lire et de modifier le planning, le répertoire, les orgues et les demandes. Disponible aussi en version stable, éteint par défaut, réservé aux administrateurs, autorisé par OAuth seulement ; jamais de comptes, de droits ni de secrets. Un assistant qui crée une série doit donner une date de fin ou un nombre d'offices. L'éteindre, changer de mot de passe ou « Oublier mes appareils » retire les accès, et une restauration ne les reprend pas.

Création d'un office : l'heure est vide par défaut ; une série sans « Jusqu'au » va jusqu'à un an après la première date.

Programme type : un moment exclu pendant l'Avent et le Carême, comme le Gloria, l'est aussi le 2 novembre, même un dimanche. Nouvelle case « sauf en semaine dans l'octave de Pâques ».

Attribution des rôles : vue « Par personne » par créneaux, pour mettre ou retirer une personne sur toute la période ; charge en barres seules. La page n'est plus dans le menu et s'ouvre depuis le planning.

Préparer les programmes : copie d'un programme vers les offices similaires du jour, rappels « Avant » et « Après » entre offices comparables (une messe anticipée compte comme un dimanche), partition ouverte dans une fenêtre, récapitulatif d'une semaine avec les programmes identiques regroupés. Un moment qui reprend une partition saisie compte comme rempli.

« Publier » sur le planning : case, décochée, pour publier aussi les programmes terminés de la période.

Répertoire : partition « par défaut » d'un chant ; « Messe » devient « Ordinaire de messe » ; annexes retirées de la liste des recueils ; un clic sur la couverture ouvre le PDF ; l'export peut inclure les chants archivés et contient les couvertures.

Orgues : avertissement quand le lieu de l'orgue en occupe un autre où un orgue est déjà réservé.

Extérieurs : la suppression est bloquée tant qu'il reste des affectations ou des réservations à venir ; « Libérer » les retire. Ce bouton demande le droit d'effacer les données d'une personne, et agit même sans le droit d'affecter ou de gérer les orgues.

Réglages : carte « Relancer l'assistant de configuration ».

Réglages : un accueil rangé par thèmes, avec une recherche, et des pages courtes à la place de la page « Général ».

Recueils personnalisés : un choix de chants et de partitions déjà au répertoire, dans l'ordre voulu, avec sommaire, page de garde modifiable et PDF simple ou prêt pour impression.

PDF : en-tête des programmes compact (date, lieu et langues sur une ligne) et modifiable, programmes d'une période (un an au plus) réunis en un seul PDF. Seul un programme publié et non vide, d'un office publié, s'exporte ; la page de l'office rappelle de le publier, et l'export d'une période signale les offices non inclus.

Répertoire : champ facultatif « Messe » pour distinguer les chants de même titre ; liste des chants groupée (messe, moment, temps liturgique, recueil ou langue) ; recueils avec catégorie, tri et groupe.

Paroles : mise en forme Markdown (gras, italique), relevé nettoyé, et paroles imprimables sur la feuille de chants.

## 0.1.0-beta.2

Mode démonstration (`DEMO=1`) : consultation seulement, aucun e-mail envoyé, comptes d'essai affichés à la connexion, données inventées recréées par `manage.py demo`.

## 0.1.0-beta

Première version publiée : planning des offices et absences, calendrier liturgique, répertoire et partitions, orgues et réservations, annuaire, droits par compte, double authentification, sauvegardes chiffrées.
