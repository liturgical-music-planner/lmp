from django.urls import path

from . import views, vues_lot, vues_maker

# Connecté, puis par le lien d'un extérieur (voir `programme.avec_acces`).
PROGRAMME = [
    route
    for nom, mot in (("composer", "edit"), ("ligne", "line"), ("chercher", "search"), ("publier", "publish"), ("depublier", "unpublish"), ("pdf", "pdf"), ("fichier", "file"), ("retirer", "file/remove"), ("lectures", "readings"))
    for vue in [getattr(views, f"programme_{nom}")]
    for route in (
        path(f"services/<int:pk>/{mot}/", vue, name=f"programme_{nom}"),
        path(f"access/<str:jeton>/services/<int:pk>/{mot}/", vue, name=f"programme_{nom}_lien"),
    )
]

urlpatterns = [
    *PROGRAMME,
    path("", views.chants, name="chants"),
    path("services/maker/", vues_maker.maker, name="maker"),
    path("services/maker/calendar/", vues_maker.maker_agenda, name="maker_agenda"),
    path("services/maker/publish/", vues_maker.maker_publier, name="maker_publier"),
    path("services/maker/<int:pk>/", vues_maker.maker_office, name="maker_office"),
    path("services/programs/", views.programmes_periode, name="programmes_periode"),
    path("export/", views.exporter, name="repertoire_exporter"),
    path("import/", views.importer, name="repertoire_importer"),
    path("import/<int:pk>/", views.importer_verifier, name="import"),
    path("import/<int:pk>/delete/", views.import_supprimer, name="import_supprimer"),
    path("bulk/", vues_lot.chants_lot, name="chants_lot"),
    path("books/bulk/", vues_lot.recueils_lot, name="recueils_lot"),
    path("moments/bulk/", vues_lot.moments_lot, name="moments_lot"),
    path("seasons/bulk/", vues_lot.temps_lot, name="temps_lot"),
    path("new/", views.chant_creer, name="chant_creer"),
    path("<int:pk>/", views.chant, name="chant"),
    path("<int:pk>/edit/", views.chant_modifier, name="chant_modifier"),
    path("<int:pk>/lyrics/", views.chant_paroles, name="chant_paroles"),
    path("<int:pk>/archive/", views.chant_archiver, name="chant_archiver"),
    path("<int:pk>/merge/", views.chant_fusionner, name="chant_fusionner"),
    path("<int:pk>/delete/", views.chant_supprimer, name="chant_supprimer"),
    path("<int:pk>/scores/new/", views.partition_creer, name="chant_partition"),
    path("scores/<int:pk>/", views.partition, name="partition"),
    path("scores/<int:pk>/edit/", views.partition_modifier, name="partition_modifier"),
    path("scores/<int:pk>/delete/", views.partition_supprimer, name="partition_supprimer"),
    path("scores/<int:pk>/submit/", views.partition_proposer, name="partition_proposer"),
    path("scores/<int:pk>/review/", views.partition_traiter, name="partition_traiter"),
    path("search/", views.chants_chercher, name="chants_chercher"),
    path("pick/", views.chant_choisir, name="chant_choisir"),
    path("books/", views.recueils, name="recueils"),
    path("books/new/", views.recueil_editer, name="recueil_creer"),
    path("books/<int:pk>/", views.recueil, name="recueil"),
    path("books/<int:pk>/contents/", views.recueil_sommaire, name="recueil_sommaire"),
    path("books/<int:pk>/cover/", views.recueil_couverture, name="recueil_couverture"),
    path("books/<int:pk>/edit/", views.recueil_editer, name="recueil_modifier"),
    path("books/<int:pk>/replace-pdf/", views.recueil_pdf, name="recueil_pdf_remplacer"),
    path("books/<int:pk>/delete/", views.recueil_supprimer, name="recueil_supprimer"),
    path("books/<int:pk>/pdf/", views.recueil_fichier, name="recueil_fichier"),
    path("books/custom/new/", views.recueil_perso_editer, name="recueil_perso_creer"),
    path("books/custom/search/", views.recueil_perso_chercher, name="recueil_perso_chercher"),
    path("books/custom/line/", views.recueil_perso_ligne, name="recueil_perso_ligne"),
    path("books/custom/<int:pk>/", views.recueil_perso, name="recueil_perso"),
    path("books/custom/<int:pk>/pdf/", views.recueil_perso_pdf, name="recueil_perso_pdf"),
    path("books/custom/<int:pk>/edit/", views.recueil_perso_editer, name="recueil_perso_modifier"),
    path("books/custom/<int:pk>/delete/", views.recueil_perso_supprimer, name="recueil_perso_supprimer"),
    path("references/<int:pk>/", views.reference_modifier, name="reference_modifier"),
    path("references/<int:pk>/delete/", views.reference_supprimer, name="reference_supprimer"),
    path("uploads/", views.depots, name="depots"),
    path("uploads/assign/", views.depots_ranger, name="depots_ranger"),
    path("requests/", views.demandes, name="demandes"),
    path("categories/", views.classement, name="classement"),
    path("program-templates/<int:pk>/", views.programme_type, name="type_programme"),
    path("program-templates/<int:pk>/reorder/", views.programme_type_ranger, name="type_programme_ranger"),
    path("moments/reorder/", views.moments_ranger, name="moments_ranger"),
    path("seasons/reorder/", views.temps_ranger, name="temps_ranger"),
    path("moments/new/", views.moment_editer, name="moment_creer"),
    path("moments/<int:pk>/", views.moment_editer, name="moment_modifier"),
    path("moments/<int:pk>/delete/", views.moment_supprimer, name="moment_supprimer"),
    path("seasons/new/", views.temps_editer, name="temps_creer"),
    path("seasons/<int:pk>/", views.temps_editer, name="temps_modifier"),
    path("seasons/<int:pk>/delete/", views.temps_supprimer, name="temps_supprimer"),
]
