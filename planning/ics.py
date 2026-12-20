"""Agenda au format iCalendar (RFC 5545)."""

from datetime import UTC

from django.utils.timezone import now


def echapper(texte):
    texte = texte.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return texte.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def plier(ligne):
    """Au plus 75 octets par ligne, sans couper un caractère."""
    morceaux, courant = [], ""
    for caractere in ligne:
        if len((courant + caractere).encode()) > 75:
            morceaux.append(courant)
            courant = " "
        courant += caractere
    return "\r\n".join([*morceaux, courant])


def instant(date):
    return date.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def agenda(nom, hote, evenements):
    """`evenements` : (office, titre, description, adresse web, statut)."""
    lignes = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//LMP//planning//FR", "METHOD:PUBLISH"]
    lignes += [f"X-WR-CALNAME:{echapper(nom)}", "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for office, titre, description, url, statut in evenements:
        lignes += [
            "BEGIN:VEVENT",
            f"UID:office-{office.pk}@{hote}",
            f"DTSTAMP:{instant(now())}",
            f"DTSTART:{instant(office.debut)}",
            f"DTEND:{instant(office.fin)}",
            f"SUMMARY:{echapper(titre)}",
            f"DESCRIPTION:{echapper(description)}",
            f"URL:{url}",
            f"STATUS:{statut}",
        ]
        if office.lieu:
            lignes.append("LOCATION:" + echapper(", ".join(filter(None, [office.lieu.nom, office.lieu.adresse]))))
        lignes.append("END:VEVENT")
    return "\r\n".join(plier(ligne) for ligne in [*lignes, "END:VCALENDAR"]) + "\r\n"
