"""Vorratsbestand: was vom Einkauf übrig bleibt, zählt beim nächsten Mal mit.

Ein Rezept braucht 10 g Paprikapulver, im Regal steht die 50-g-Dose. Bisher
stand sie in der nächsten Woche wieder auf dem Zettel, obwohl 40 g im Schrank
stehen. Hier wird Woche für Woche gebucht:

* **gekauft** – was in Mealie abgehakt wurde, kam ins Haus. Die Menge steht in
  den ``extras`` des Eintrags, es ist die ganze Packung.
* **verbraucht** – was die Rezepte der Woche davon gebraucht haben. Die Zahl
  kommt aus dem Plan, nicht vom Zettel: auch eine Woche, in der nichts zu
  kaufen war, leert den Schrank.

Der Rest ist der Bestand, und der wird beim Erzeugen der nächsten Listen
abgezogen (Abschnitt 5.3 der Spec). Deckt er den Bedarf, steht die Zutat
nicht mehr auf dem Zettel – genau das soll bei Gewürzen, Salz und Zucker
passieren.

Gebucht wird eine Woche genau einmal. Der Sync läuft öfter, als eingekauft
wird, deshalb merkt sich die Datei die erledigten Wochen.

Nur haltbare Zutaten. Für Frischware wäre die Rechnung falsch: ein halbes
Kilo Tomaten liegt nächste Woche nicht mehr im Kühlschrank.

Dass der Schrank nur rechnerisch stimmt, ist eingeplant: die Oberfläche
zeigt den Bestand unter „Vorrat" und lässt ihn von Hand korrigieren
(:func:`setze`, :func:`leere`).

``plans/vorrat.json`` ist Laufzeitstand und liegt im Volume, nicht im Repo.
Von Hand gepflegte Vorräte stehen weiter in ``data/bestand.yaml``; wo beide
dieselbe Zutat nennen, gilt die gebuchte Zahl.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from . import units
from .config import Config

log = logging.getLogger(__name__)

#: So viele gebuchte Wochen bleiben in der Datei. Sie sind nur dazu da, eine
#: Woche nicht zweimal zu verrechnen – ein halbes Jahr ist dafür reichlich.
WOCHEN_IM_GEDAECHTNIS = 26


@dataclass
class Bestand:
    """Was im Schrank steht, und welche Wochen schon verrechnet sind."""

    #: Kurzname der Zutat -> (Menge, Basiseinheit).
    stand: dict[str, tuple[float, str]] = field(default_factory=dict)
    #: Freitage der gebuchten Wochen als ``JJJJ-MM-TT``, älteste zuerst.
    gebucht: list[str] = field(default_factory=list)


def pfad(config: Config) -> Path:
    """Liegt bei den Plänen: das ist Laufzeitstand, kein Stammdatum."""
    return config.plans_dir / "vorrat.json"


def lade(config: Config) -> Bestand:
    """Den gebuchten Bestand lesen. Fehlt die Datei, ist der Schrank leer."""
    datei = pfad(config)
    if not datei.is_file():
        return Bestand()
    try:
        roh = json.loads(datei.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Vorrat %s unlesbar (%s), fange bei leer an", datei, exc)
        return Bestand()

    stand: dict[str, tuple[float, str]] = {}
    for slug, eintrag in (roh.get("stand") or {}).items():
        if not isinstance(eintrag, dict):
            continue
        try:
            menge = float(eintrag.get("menge", 0))
        except (TypeError, ValueError):
            continue
        einheit = str(eintrag.get("einheit") or "")
        if menge > 0 and einheit:
            stand[str(slug)] = (menge, einheit)
    gebucht = [str(w) for w in (roh.get("gebucht") or [])]
    return Bestand(stand=stand, gebucht=gebucht)


def speichere(config: Config, bestand: Bestand) -> Path:
    """Den Bestand schreiben, sortiert – so bleibt die Datei lesbar."""
    datei = pfad(config)
    datei.parent.mkdir(parents=True, exist_ok=True)
    daten = {
        "stand": {
            slug: {"menge": menge, "einheit": einheit}
            for slug, (menge, einheit) in sorted(bestand.stand.items())
        },
        "gebucht": bestand.gebucht,
    }
    datei.write_text(
        json.dumps(daten, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return datei


class VorratFehler(ValueError):
    """Eine Eingabe von Hand passt nicht zum Bestand."""


def setze(config: Config, slug: str, menge: float, einheit: str = "") -> Bestand:
    """Einen Posten von Hand setzen. ``menge <= 0`` nimmt ihn heraus.

    Die Buchung rechnet, der Mensch sieht nach: steht die Dose halb leer im
    Regal, gilt die Zahl von Hand. ``einheit`` ist nur für neue Posten
    nötig, sonst bleibt die des Bestands stehen - eine andere Dimension
    wäre ein Rechenfehler und wird abgelehnt.
    """
    bestand = lade(config)
    alt = bestand.stand.get(slug)
    quelle = einheit or (alt[1] if alt else "")
    if not quelle:
        raise VorratFehler(f"{slug}: ohne Einheit lässt sich nichts eintragen.")
    gerechnet, basis = units.in_basis(menge, quelle)
    if alt and basis != alt[1]:
        raise VorratFehler(
            f"{slug}: {units.einheit_anzeige(basis)} passt nicht zu "
            f"{units.einheit_anzeige(alt[1])} im Schrank."
        )
    if gerechnet > 0:
        bestand.stand[slug] = (round(gerechnet, 3), basis)
    else:
        bestand.stand.pop(slug, None)
    speichere(config, bestand)
    return bestand


def leere(config: Config) -> Bestand:
    """Nach einer Inventur: der Schrank ist leer.

    Die gebuchten Wochen bleiben stehen. Sie sagen nur, was schon verrechnet
    ist, und dürfen nach einem Nullstand nicht noch einmal laufen.
    """
    bestand = lade(config)
    bestand.stand.clear()
    speichere(config, bestand)
    return bestand


def zusammen(config: Config) -> dict[str, tuple[float, str]]:
    """Was im Haus ist: von Hand gepflegt und gebucht in einer Rechnung.

    ``data/bestand.yaml`` ist der von Hand gepflegte Teil (Spec 5.3), die
    gebuchten Reste kommen aus :func:`lade`. Nennen beide dieselbe Zutat,
    gilt die gebuchte Zahl – sie ist die jüngere.
    """
    from . import shopping

    bestand = shopping.lade_bestand(config.data_dir / "bestand.yaml")
    bestand |= lade(config).stand
    return bestand


def _basis(wert: tuple[float, str] | None) -> tuple[float, str]:
    """Menge und Einheit in die Basiseinheit, oder (0, '')."""
    if wert is None:
        return (0.0, "")
    menge, einheit = wert
    if not einheit:
        return (0.0, "")
    gerechnet, basis = units.in_basis(menge, einheit)
    return (gerechnet, basis)


def buche(
    bestand: Bestand,
    woche: str,
    verbraucht: dict[str, tuple[float, str]],
    gekauft: dict[str, tuple[float, str]],
) -> bool:
    """Eine abgelaufene Woche verrechnen: Bestand plus gekauft minus verbraucht.

    ``False``, wenn die Woche schon gebucht war – dann bleibt alles, wie es
    ist. Ein Bestand wird nie negativ: wurde nicht gekauft, was gebraucht
    war, hat der Haushalt improvisiert, und der Schrank ist leer.
    """
    if woche in bestand.gebucht:
        return False

    for slug in sorted(set(verbraucht) | set(gekauft)):
        alt_menge, alt_einheit = bestand.stand.get(slug, (0.0, ""))
        plus, plus_einheit = _basis(gekauft.get(slug))
        minus, minus_einheit = _basis(verbraucht.get(slug))
        einheiten = {e for e in (alt_einheit, plus_einheit, minus_einheit) if e}
        if len(einheiten) > 1:
            # Stück gegen Gramm lässt sich hier nicht umrechnen. Lieber nicht
            # buchen als eine Zahl erfinden, die später Einkäufe streicht.
            log.warning(
                "Vorrat %s: %s passen nicht zusammen, Woche %s nicht gebucht",
                slug,
                sorted(einheiten),
                woche,
            )
            continue
        einheit = next(iter(einheiten), "")
        neu = round(max(0.0, alt_menge + plus - minus), 3)
        if neu > 0 and einheit:
            bestand.stand[slug] = (neu, einheit)
        else:
            bestand.stand.pop(slug, None)

    bestand.gebucht.append(woche)
    del bestand.gebucht[:-WOCHEN_IM_GEDAECHTNIS]
    return True
