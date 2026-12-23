"""Registre des outils offerts aux assistants (MCP).

Ajouter un outil : écrire une fonction `f(compte, **arguments) -> dict`, ou `(dict, [images PNG])`, dans un fichier importé par `apps.py`, avec `@outil(…)`.
- `droit` : le droit existant exigé, « module.droit » ; None seulement si l'outil ne montre que ce qui est propre au compte ;
- `ecrit` : vrai dès qu'il change quelque chose ; il faut alors l'interrupteur de l'instance et la portée du jeton ;
- `parametres` : {nom: schéma JSON}, limité à ce que `valider` contrôle.
Le droit ouvre l'outil, il ne filtre pas ce qu'il montre : passer par `visibles(compte)`, comme les pages.
Une erreur à dire à l'assistant se lève avec `ErreurOutil`. Tout ce qu'un outil en erreur a écrit est annulé.
Leurs textes sont lus par des machines : ils restent en français, sans traduction.
"""

from collections.abc import Callable
from dataclasses import dataclass

OUTILS = {}
TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


class ErreurOutil(Exception):
    """Message destiné à l'assistant : ni secret ni détail interne."""


@dataclass(frozen=True)
class Outil:
    nom: str
    titre: str
    description: str
    droit: str | None
    ecrit: bool
    schema: dict
    fonction: Callable

    def permis(self, compte):
        return self.droit is None or compte.has_perm(self.droit)

    def decrire(self):
        return {
            "name": self.nom, "title": self.titre, "description": self.description, "inputSchema": self.schema,
            "annotations": {"readOnlyHint": not self.ecrit, "destructiveHint": self.ecrit, "openWorldHint": False},
        }


def objet(parametres, requis=()):
    return {"type": "object", "properties": parametres, "required": list(requis), "additionalProperties": False}


def outil(titre, description, *, droit, ecrit=False, parametres=None, requis=()):
    def inscrire(fonction):
        OUTILS[fonction.__name__] = Outil(fonction.__name__, titre, description, droit, ecrit, objet(parametres or {}, requis), fonction)
        return fonction

    return inscrire


def _controler(nom, valeur, schema):
    attendu = TYPES[schema["type"]]
    if not isinstance(valeur, attendu) or attendu is int and isinstance(valeur, bool):
        raise ErreurOutil(f"« {nom} » : type attendu, {schema['type']}.")
    if "enum" in schema and valeur not in schema["enum"]:
        raise ErreurOutil(f"« {nom} » : valeurs possibles, {', '.join(map(str, schema['enum']))}.")
    if attendu is int and not schema.get("minimum", 1) <= valeur <= schema.get("maximum", 2**31 - 1):
        raise ErreurOutil(f"« {nom} » : nombre hors limites.")
    if attendu is str and (len(valeur) > schema.get("maxLength", 200) or "\0" in valeur):
        raise ErreurOutil(f"« {nom} » : texte trop long ou caractère interdit.")
    if attendu is list:
        if len(valeur) > schema.get("maxItems", 200):
            raise ErreurOutil(f"« {nom} » : trop d'éléments.")
        for element in valeur:
            _controler(nom, element, schema["items"])
    if attendu is dict:
        valider(schema, valeur)


def valider(schema, arguments):
    """Les arguments suivent le schéma annoncé ; sans limite écrite : entiers à partir de 1, textes de 200 caractères."""
    if inconnus := arguments.keys() - schema["properties"].keys():
        raise ErreurOutil(f"Argument inconnu : {', '.join(sorted(inconnus))[:200]}.")
    if manquants := set(schema["required"]) - arguments.keys():
        raise ErreurOutil(f"Argument manquant : {', '.join(sorted(manquants))}.")
    for nom, valeur in arguments.items():
        _controler(nom, valeur, schema["properties"][nom])
