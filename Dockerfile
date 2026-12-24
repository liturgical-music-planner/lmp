FROM python:3.13-slim
LABEL org.opencontainers.image.source="https://github.com/liturgical-music-planner/lmp"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
# pg_dump, pg_restore et psql des sauvegardes : même version majeure que le service « base » de compose.yaml.
# gettext : compilation des traductions, et contrôle de celles-ci dans les tests.
# poppler-utils et tesseract : lecture des paroles dans les partitions, scans compris.
# osd (orientation, 10 Mo), imposé par le paquet, ne sert pas.
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client-17 gettext \
    poppler-utils tesseract-ocr tesseract-ocr-fra tesseract-ocr-lat tesseract-ocr-ita tesseract-ocr-spa tesseract-ocr-deu tesseract-ocr-nld \
    && rm -rf /var/lib/apt/lists/* /usr/share/tesseract-ocr/5/tessdata/osd.traineddata
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# La copie garde les droits du serveur : des fichiers illisibles pour les autres (umask 077, sudo) bloqueraient « app ».
RUN CLE_SECRETE=construction python manage.py compilemessages
RUN chmod -R a+rX /app
RUN CLE_SECRETE=construction python manage.py collectstatic --noinput
# Un volume neuf reprend le propriétaire de ce dossier.
RUN useradd --system app && install -d -o app /fichiers /sauvegardes
USER app
EXPOSE 8000
# Un fil par connexion : un navigateur en ouvre plusieurs d'avance, et chacune en occupe un quelques secondes.
# Un seul processus : le compteur d'échecs de connexion est en mémoire (socle/forms.py).
# Au démarrage, une sauvegarde coupée par l'arrêt ne bloque plus les suivantes.
# En fond, chaque heure et sans visite : sauvegardes dues, calendrier d'AELF, recherche d'une nouvelle version ; la boucle s'arrête avec le conteneur.
CMD ["sh", "-c", "python manage.py migrate --noinput || { echo 'Démarrage arrêté : la base de données n’a pas pu être préparée (détail ci-dessus). Vérifiez que le service « base » est démarré (docker compose ps) et que BASE_MDP du fichier .env est le mot de passe donné à la création de la base, puis lancez : docker compose up -d' >&2; exit 1; }; python manage.py backup --startup; while sleep 3600; do python manage.py backup --if-due; python manage.py import_calendar; python manage.py check_version; done & exec gunicorn config.wsgi --bind 0.0.0.0:8000 --workers 1 --threads 32 --no-control-socket"]
