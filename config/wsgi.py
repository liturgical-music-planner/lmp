import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
application = get_wsgi_application()

from socle.vues_installation import annoncer  # noqa: E402  après le chargement de Django

annoncer()
