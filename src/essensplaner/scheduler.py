"""Eingebauter Scheduler für den Dauerbetrieb im Container.

In Coolify kann man beides haben: zwei Scheduled Tasks, die
``essensplaner send-weekly`` bzw. ``essensplaner generate-month`` aufrufen,
oder diesen Prozess als normalen Service laufen lassen. Letzteres ist
portabler – beim Umzug ins Homelab läuft derselbe Container ohne externen
Cron weiter.

Termine (Zeitzone aus der Konfiguration, Default Europe/Berlin):

* ``send-weekly``    jeden Freitag zur konfigurierten Uhrzeit, Default 07:00
* ``generate-month`` am vorletzten Freitag des Monats, 30 Minuten später
* ``vorschlag``      Mittwoch 19:30 (``ablauf``), nur mit ``NTFY_TOPIC``: die
  Gerichte der Woche ab Freitag als Push, siehe :mod:`essensplaner.wochenablauf`
* ``mealie-einkauf`` Rückfall am konfigurierten Tag (Default Donnerstag 18:00),
  nur mit ``MEALIE_URL``/``MEALIE_TOKEN``: der Zettel für den nächsten
  Freitag, falls niemand in der Oberfläche auf „Zettel fertig“ getippt hat.
  Danach Angebotsscanner und Push wie beim Knopf.

Jede Aufgabe wird pro Termin höchstens einmal ausgeführt. Der Zustand liegt
in ``plans/state.json``, damit ein Neustart nicht zu einer zweiten Mail führt.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta

from . import kalender, wochenablauf
from .config import Config, Termine
from .runner import (
    Kontext,
    einkauf_nach_mealie,
    generate_month,
    lade_state,
    plan_laden_oder_erzeugen,
    plan_nach_mealie,
    send_reminder,
    send_weekly,
    speichere_state,
)

log = logging.getLogger("essensplaner.scheduler")

#: Abstand zwischen zwei Prüfungen.
TICK_SEKUNDEN = 30

#: Die Monatsaufgabe läuft so viele Minuten nach der Wochenmail.
MONATS_VERSATZ_MINUTEN = 30


class Scheduler:
    """Prüft im Takt, ob eine Aufgabe fällig ist, und führt sie aus."""

    def __init__(self, config: Config) -> None:
        self.config = config
        # Wochentage und Uhrzeiten stehen als Text in der Konfiguration und
        # werden einmal beim Start übersetzt, nicht bei jeder Prüfung. Ein
        # ausgeschalteter oder vertippter Tag heißt dort ``None`` – die
        # Wochenmail ist wichtiger als die Erinnerung.
        self.termine = Termine.aus_config(config)

    # ------------------------------------------------------------ Fälligkeit

    def _nach_uhrzeit(self, jetzt: datetime, versatz_minuten: int = 0) -> bool:
        termin = jetzt.replace(
            hour=self.termine.stunde, minute=self.termine.minute, second=0, microsecond=0
        ) + timedelta(minutes=versatz_minuten)
        # Ein Fenster von zwei Stunden, damit ein Neustart am Morgen die Mail
        # noch auslöst, ein Neustart am Abend aber nicht.
        return termin <= jetzt < termin + timedelta(hours=2)

    def wochenmail_faellig(self, jetzt: datetime, state: dict[str, str]) -> date | None:
        heute = jetzt.date()
        if heute.weekday() != kalender.FREITAG:
            return None
        if not self._nach_uhrzeit(jetzt):
            return None
        if state.get("send-weekly") == heute.isoformat():
            return None
        return heute

    def erinnerung_faellig(self, jetzt: datetime, state: dict[str, str]) -> date | None:
        """Der Freitag, dessen Einkauf die Erinnerung ankündigt – oder ``None``.

        Die Erinnerung läuft am Abend davor und meint deshalb die Woche, die
        erst beginnt. Sie hat eine eigene Uhrzeit, weil sie abends kommt und
        nicht zum Frühstück: deshalb ein eigenes Zeitfenster statt des
        Versatzes, mit dem die Monatsmail an der Wochenmail hängt.
        """
        if self.termine.erinnerung_tag is None:
            return None
        heute = jetzt.date()
        if heute.weekday() != self.termine.erinnerung_tag:
            return None
        termin = jetzt.replace(
            hour=self.termine.erinnerung_stunde,
            minute=self.termine.erinnerung_minute,
            second=0,
            microsecond=0,
        )
        if not termin <= jetzt < termin + timedelta(hours=2):
            return None
        freitag = kalender.naechster_freitag(heute, inklusiv=False)
        if state.get("erinnerung") == freitag.isoformat():
            return None
        return freitag

    def mealie_einkauf_faellig(self, jetzt: datetime, state: dict[str, str]) -> date | None:
        """Der Freitag, dessen Zettel jetzt nach Mealie gehört – oder ``None``."""
        if self.termine.einkauf_tag is None or not self.config.mealie_konfiguriert:
            return None
        heute = jetzt.date()
        if heute.weekday() != self.termine.einkauf_tag:
            return None
        termin = jetzt.replace(
            hour=self.termine.einkauf_stunde,
            minute=self.termine.einkauf_minute,
            second=0,
            microsecond=0,
        )
        if not termin <= jetzt < termin + timedelta(hours=2):
            return None
        freitag = kalender.naechster_freitag(heute)
        if state.get("mealie-einkauf") == freitag.isoformat():
            return None
        return freitag

    def vorschlag_faellig(self, jetzt: datetime, state: dict[str, str]) -> date | None:
        """Der Freitag, dessen Gerichte jetzt per Push vorgeschlagen werden – oder ``None``."""
        if self.termine.vorschlag_tag is None or not wochenablauf.ntfy_konfiguriert():
            return None
        heute = jetzt.date()
        if heute.weekday() != self.termine.vorschlag_tag:
            return None
        termin = jetzt.replace(
            hour=self.termine.vorschlag_stunde,
            minute=self.termine.vorschlag_minute,
            second=0,
            microsecond=0,
        )
        if not termin <= jetzt < termin + timedelta(hours=2):
            return None
        freitag = kalender.naechster_freitag(heute, inklusiv=False)
        if state.get("vorschlag") == freitag.isoformat():
            return None
        return freitag

    def monatsplan_faellig(self, jetzt: datetime, state: dict[str, str]) -> str | None:
        heute = jetzt.date()
        if heute.weekday() != kalender.FREITAG:
            return None
        try:
            if heute != kalender.vorletzter_freitag(heute.year, heute.month):
                return None
        except ValueError:
            return None
        if not self._nach_uhrzeit(jetzt, MONATS_VERSATZ_MINUTEN):
            return None
        jahr, nr = kalender.folgemonat(heute.year, heute.month)
        monat = kalender.monat_str(jahr, nr)
        if state.get("generate-month") == monat:
            return None
        return monat

    # ----------------------------------------------------------------- Lauf

    def tick(self, jetzt: datetime | None = None) -> list[str]:
        """Einmal prüfen und fällige Aufgaben ausführen."""
        jetzt = jetzt or datetime.now(self.termine.zone)
        state = lade_state(self.config)
        erledigt: list[str] = []

        monat = self.monatsplan_faellig(jetzt, state)
        if monat:
            try:
                ctx = Kontext.laden(self.config)
                ergebnis = generate_month(
                    ctx,
                    monat=monat,
                    heute=jetzt.date(),
                    mail_senden=self.config.smtp.konfiguriert,
                )
                log.info("%s", ergebnis)
                state["generate-month"] = monat
                speichere_state(self.config, state)
                erledigt.append(str(ergebnis))
                if self.config.mealie_konfiguriert:
                    try:
                        bericht = plan_nach_mealie(ctx, monat=monat)
                        text = (
                            f"mealie-plan {monat}: {len(bericht.angelegt)} neu, "
                            f"{len(bericht.aktualisiert)} geändert"
                        )
                        log.info("%s", text)
                        erledigt.append(text)
                    except Exception as exc:  # noqa: BLE001
                        # Beiwerk: der Monatsplan steht schon, die Mail ist raus.
                        log.exception("mealie-plan für %s fehlgeschlagen: %s", monat, exc)
            except Exception as exc:  # noqa: BLE001
                # Ein Fehler darf den Scheduler nicht beenden – sonst fällt
                # auch die Wochenmail aus.
                log.exception("generate-month für %s fehlgeschlagen: %s", monat, exc)

        tag = self.wochenmail_faellig(jetzt, state)
        if tag:
            try:
                ctx = Kontext.laden(self.config)
                ergebnis = send_weekly(ctx, tag=tag, mail_senden=self.config.smtp.konfiguriert)
                log.info("%s", ergebnis)
                state["send-weekly"] = tag.isoformat()
                speichere_state(self.config, state)
                erledigt.append(str(ergebnis))
            except Exception as exc:  # noqa: BLE001
                log.exception("send-weekly für %s fehlgeschlagen: %s", tag, exc)

        freitag = self.erinnerung_faellig(jetzt, state)
        if freitag:
            try:
                ctx = Kontext.laden(self.config)
                ergebnis = send_reminder(
                    ctx, freitag=freitag, mail_senden=self.config.smtp.konfiguriert
                )
                log.info("%s", ergebnis)
                state["erinnerung"] = freitag.isoformat()
                speichere_state(self.config, state)
                erledigt.append(str(ergebnis))
            except Exception as exc:  # noqa: BLE001
                # Wie oben: ein Fehler hier darf den Scheduler nicht beenden.
                # Die Erinnerung ist Beiwerk, die Freitagsmail ist es nicht.
                log.exception("Erinnerung für %s fehlgeschlagen: %s", freitag, exc)

        freitag = self.vorschlag_faellig(jetzt, state)
        if freitag:
            try:
                ctx = Kontext.laden(self.config)
                plan, _ = plan_laden_oder_erzeugen(ctx, kalender.monat_der_woche(freitag))
                woche = plan.woche_ab(freitag) or plan.woche_fuer(freitag)
                if woche is None:
                    raise ValueError(f"keine Woche ab {freitag} im Plan")
                push = wochenablauf.vorschlag_push(woche, self.config.slot_kochtag)
                if not wochenablauf.sende_push(push):
                    raise RuntimeError("ntfy hat den Vorschlag nicht angenommen")
                text = f"vorschlag {freitag}: {len(woche.meals)} Gerichte per ntfy"
                log.info("%s", text)
                state["vorschlag"] = freitag.isoformat()
                speichere_state(self.config, state)
                erledigt.append(text)
            except Exception as exc:  # noqa: BLE001
                # Ohne Eintrag im Zustand versucht es der nächste Takt erneut,
                # solange das Zeitfenster offen ist.
                log.exception("Vorschlag für %s fehlgeschlagen: %s", freitag, exc)

        freitag = self.mealie_einkauf_faellig(jetzt, state)
        if freitag:
            try:
                ctx = Kontext.laden(self.config)
                bericht = einkauf_nach_mealie(ctx, freitag=freitag)
                text = (
                    f"mealie-einkauf {freitag}: {len(bericht.angelegt)} neu, "
                    f"{len(bericht.aktualisiert)} geändert, {len(bericht.geloescht)} gelöscht"
                )
                log.info("%s", text)
                state["mealie-einkauf"] = freitag.isoformat()
                speichere_state(self.config, state)
                erledigt.append(text)
                # Scanner und Push im Hintergrund: der Scanner braucht Minuten,
                # der Takt soll weiterlaufen.
                threading.Thread(
                    target=wochenablauf.nach_dem_uebertragen,
                    args=(freitag, wochenablauf.posten_aus_bericht(bericht), True),
                    name="nach-dem-uebertragen",
                    daemon=True,
                ).start()
            except Exception as exc:  # noqa: BLE001
                # Mealie ist Beiwerk: ein Ausfall dort darf die Mails nicht stoppen.
                log.exception("mealie-einkauf für %s fehlgeschlagen: %s", freitag, exc)

        return erledigt

    def run(self, einmal: bool = False) -> None:
        """Dauerlauf. Beendet sich nur bei SIGTERM/SIGINT oder mit ``einmal``."""
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        )
        jetzt = datetime.now(self.termine.zone)
        log.info(
            "Scheduler gestartet. Zeitzone %s, Wochenmail Freitag %02d:%02d, "
            "Monatsplan am vorletzten Freitag %02d:%02d. Jetzt ist %s.",
            self.config.zeitzone,
            self.termine.stunde,
            self.termine.minute,
            (self.termine.stunde + (self.termine.minute + MONATS_VERSATZ_MINUTEN) // 60) % 24,
            (self.termine.minute + MONATS_VERSATZ_MINUTEN) % 60,
            jetzt.strftime("%Y-%m-%d %H:%M %Z"),
        )
        if self.termine.erinnerung_tag is None:
            log.info("Erinnerung aus (erinnerung_tag ist nicht gesetzt).")
        else:
            log.info(
                "Erinnerung %s %02d:%02d für den Einkauf am Folgetag.",
                kalender.WOCHENTAGE[self.termine.erinnerung_tag],
                self.termine.erinnerung_stunde,
                self.termine.erinnerung_minute,
            )
        if wochenablauf.ntfy_konfiguriert() and self.termine.vorschlag_tag is not None:
            log.info(
                "Vorschlag per ntfy %s %02d:%02d für die Woche ab Freitag.",
                kalender.WOCHENTAGE[self.termine.vorschlag_tag],
                self.termine.vorschlag_stunde,
                self.termine.vorschlag_minute,
            )
        if self.config.mealie_konfiguriert and self.termine.einkauf_tag is not None:
            log.info(
                "Mealie-Einkauf spätestens %s %02d:%02d in die Liste %r.",
                kalender.WOCHENTAGE[self.termine.einkauf_tag],
                self.termine.einkauf_stunde,
                self.termine.einkauf_minute,
                self.config.mealie_einkaufsliste,
            )
        if self.config.smtp.konfiguriert:
            log.info("Empfänger: %s", ", ".join(self.config.mail_empfaenger) or "(keine)")
        else:
            # Ohne SMTP wird trotzdem geplant – nur eben nichts verschickt.
            # Die Pläne stehen in der Weboberfläche, das reicht als Betrieb.
            log.info(
                "Kein SMTP konfiguriert: Pläne werden erzeugt, aber keine Mails "
                "verschickt. Der Plan steht in der Weboberfläche."
            )

        while True:
            self.tick()
            if einmal:
                return
            time.sleep(TICK_SEKUNDEN)
