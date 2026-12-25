from socle.depart import fournisseur
from socle.models import Utilisateur

from .models import Absence, Autorisation, Habitude, Lien


@fournisseur
def planning(personne):
    """Absences (avec leur motif), habitudes et liens d'accès supprimés ; offices, affectations et candidatures restent."""
    f = {"personne": personne} if isinstance(personne, Utilisateur) else {"exterieur": personne}
    Lien.objects.filter(**f).delete()
    Habitude.objects.filter(**f).delete()
    if isinstance(personne, Utilisateur):
        Absence.objects.filter(personne=personne).delete()
    personne.competences.clear()
    if isinstance(personne, Utilisateur):
        personne.competences_par_modeles.clear()
    Autorisation.objects.filter(**f).delete()  # le fichier part avec (signal)
    type(personne).objects.filter(pk=personne.pk).update(mineur=False, majeur_le=None)
