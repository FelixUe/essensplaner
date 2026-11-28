"""Weboberfläche: den Monatsplan ansehen und Gerichte tauschen.

Der Planer würfelt einen regelkonformen Monat, der Scheduler verschickt ihn.
Was gefehlt hat: eingreifen zu können, wenn am Samstag Besuch kommt. Diese
Oberfläche zeigt den ganzen Monat und erlaubt genau eine Änderung je Slot –
ein anderes Gericht wählen. Angeboten werden nur Gerichte, die dort erlaubt
sind, und der geänderte Plan muss anschließend dieselbe Prüfung bestehen wie
ein frisch gewürfelter (siehe :mod:`essensplaner.editing`).

Die Seite steht im Internet, sobald Coolify eine Domain davorhängt. Deshalb:

* Ohne gesetztes Passwort startet sie gar nicht erst. Eine offene Seite, auf
  der Fremde den Essensplan umbauen, ist schlimmer als keine Seite.
* Anmeldung über ein Formular, Sitzung in einem signierten Cookie.
* Nach mehreren Fehlversuchen eine Pause, damit das Passwort nicht
  durchprobiert werden kann.
* Jedes Formular trägt ein Token gegen fremde Seiten, die im Namen des
  angemeldeten Browsers Gerichte tauschen könnten.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from . import data, kalender, katalog, shopping, units, vorrat, wochenablauf
from .editing import (
    AenderungsFehler,
    finde_mahlzeit,
    gericht_tauschen,
    plaetze_tauschen,
)
from .katalog import KatalogFehler
from .models import MonthPlan
from .planner import Planner, PlanungsFehler
from .rules import nur_fehler, pruefe_rezept
from .runner import (
    Kontext,
    RunnerFehler,
    einkauf_nach_mealie,
    lade_state,
    plan_nach_mealie,
    speichere_state,
)

log = logging.getLogger(__name__)

#: Standardport im Container. Coolify legt die Domain davor.
STANDARD_PORT = 8080

#: Nach so vielen Fehlversuchen von derselben Adresse ist für
#: ``SPERRE_SEKUNDEN`` Schluss.
MAX_FEHLVERSUCHE = 5
SPERRE_SEKUNDEN = 300


class WebFehler(Exception):
    """Die Oberfläche kann so nicht starten."""


@dataclass(slots=True)
class _Anmeldeversuche:
    """Fehlversuche je Absenderadresse, nur im Arbeitsspeicher.

    Ein Neustart setzt das zurück. Das ist in Ordnung: die Sperre soll
    Durchprobieren bremsen, nicht einen Angreifer dauerhaft aussperren.
    """

    versuche: dict[str, tuple[int, float]] = field(default_factory=dict)

    def gesperrt_bis(self, adresse: str) -> float:
        anzahl, zeitpunkt = self.versuche.get(adresse, (0, 0.0))
        if anzahl < MAX_FEHLVERSUCHE:
            return 0.0
        bis = zeitpunkt + SPERRE_SEKUNDEN
        return bis if bis > time.monotonic() else 0.0

    def fehlschlag(self, adresse: str) -> None:
        anzahl, _ = self.versuche.get(adresse, (0, 0.0))
        self.versuche[adresse] = (anzahl + 1, time.monotonic())

    def erfolg(self, adresse: str) -> None:
        self.versuche.pop(adresse, None)


def _passwort_aus_umgebung() -> str:
    return os.environ.get("ESSENSPLANER_WEB_PASSWORT", "").strip()


def _secret_aus_umgebung() -> str:
    gesetzt = os.environ.get("ESSENSPLANER_WEB_SECRET", "").strip()
    if gesetzt:
        return gesetzt
    # Ohne festen Wert sind alle Sitzungen nach einem Rollout ungültig.
    # Das ist nur lästig, nicht unsicher – deshalb kein harter Fehler.
    log.warning(
        "ESSENSPLANER_WEB_SECRET ist nicht gesetzt. Es wird ein zufälliger Wert "
        "erzeugt; nach jedem Neustart muss man sich neu anmelden."
    )
    return secrets.token_urlsafe(32)


def web_aktiv() -> bool:
    """Ob die Oberfläche überhaupt laufen soll."""
    return bool(_passwort_aus_umgebung())


def web_port() -> int:
    try:
        return int(os.environ.get("ESSENSPLANER_WEB_PORT", STANDARD_PORT))
    except ValueError:
        log.warning("ESSENSPLANER_WEB_PORT ist keine Zahl, nutze %d", STANDARD_PORT)
        return STANDARD_PORT


# ------------------------------------------------------------- Darstellung


def _monat_titel(monat: str) -> str:
    jahr, nr = kalender.parse_monat(monat)
    namen = (
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    )
    return f"{namen[nr - 1]} {jahr}"


def _nachbarmonat(monat: str, schritt: int) -> str:
    jahr, nr = kalender.parse_monat(monat)
    gesamt = (jahr * 12 + nr - 1) + schritt
    return kalender.monat_str(gesamt // 12, gesamt % 12 + 1)


def _aktueller_monat(heute: date | None = None) -> str:
    """Der Monat, zu dem die laufende Planungswoche gehört.

    Nicht einfach der Kalendermonat von heute: die Woche ab dem letzten
    Freitag kann schon zum Folgemonat gehören. Dann soll die Startseite auch
    dorthin führen und nicht auf einen Monat, der gerade ausläuft.
    """
    tag = heute or date.today()
    return kalender.monat_der_woche(kalender.letzter_freitag_bis(tag))


# ------------------------------------------------------------------- App


def erstelle_app(ctx: Kontext, passwort: str | None = None) -> Flask:
    """Die Flask-App bauen.

    ``ctx`` enthält Rezepte und Zutaten; die liegen im Image und ändern sich
    zur Laufzeit nicht. Die Pläne dagegen werden bei jedem Aufruf frisch
    gelesen – der Scheduler schreibt sie im selben Prozess.
    """
    geheim = passwort if passwort is not None else _passwort_aus_umgebung()
    if not geheim:
        raise WebFehler(
            "ESSENSPLANER_WEB_PASSWORT ist nicht gesetzt. Ohne Passwort startet "
            "die Oberfläche nicht – sie stünde sonst offen im Netz."
        )

    app = Flask(__name__, template_folder="templates/web", static_folder=None)
    app.config.update(
        SECRET_KEY=_secret_aus_umgebung(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Hinter Coolify läuft TLS. Lokal ohne HTTPS würde ein Secure-Cookie
        # nie ankommen, deshalb schaltbar.
        SESSION_COOKIE_SECURE=os.environ.get("ESSENSPLANER_WEB_UNSICHER", "") != "true",
        MAX_CONTENT_LENGTH=64 * 1024,
    )

    # Rezepte aus dem Image bilden die Grundlage; eigene kommen aus dem
    # Volume dazu und koennen sie ueberschreiben. Der Katalog laedt neu,
    # sobald sich etwas aendert - sonst zeigte die Oberflaeche den Stand
    # vom Containerstart.
    basis_rezepte = {
        slug: rezept
        for slug, rezept in ctx.rezepte.items()
        if not katalog.ist_eigenes(ctx.config, rezept)
    }

    class _Katalog:
        def __init__(self) -> None:
            self.neu_laden()

        def neu_laden(self) -> None:
            self.rezepte = katalog.alle_rezepte(ctx.config, basis_rezepte)
            self.gestrichen = katalog.lade_gestrichen(ctx.config)
            self.eigene = {
                slug
                for slug, rezept in self.rezepte.items()
                if katalog.ist_eigenes(ctx.config, rezept)
            }
            self.planner = Planner(
                self.rezepte, ctx.zutaten, ctx.config, gestrichen=self.gestrichen
            )

    kat = _Katalog()
    versuche = _Anmeldeversuche()

    # ---------------------------------------------------------- Hilfsmittel

    def angemeldet() -> bool:
        return session.get("angemeldet") is True

    def csrf_token() -> str:
        token = session.get("csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf"] = token
        return token

    def csrf_pruefen() -> None:
        gesendet = request.form.get("csrf", "")
        erwartet = session.get("csrf", "")
        if not erwartet or not hmac.compare_digest(gesendet, erwartet):
            abort(400, "Formular abgelaufen. Bitte die Seite neu laden.")

    def plan_holen(monat: str) -> MonthPlan | None:
        with data.PLAN_SPERRE:
            if not data.plan_vorhanden(ctx.config.plans_dir, monat):
                return None
            return data.load_plan(ctx.config.plans_dir, monat)

    app.jinja_env.globals["csrf_token"] = csrf_token
    app.jinja_env.globals["monat_titel"] = _monat_titel
    app.jinja_env.filters["datum_lang"] = kalender.formatiere_datum
    app.jinja_env.filters["datum_kurz"] = kalender.formatiere_kurz

    # ------------------------------------------------------------- Zugang

    @app.before_request
    def zugang_pruefen():
        offen = {"anmelden", "gesund"}
        if request.endpoint in offen or angemeldet():
            return None
        return redirect(url_for("anmelden", weiter=request.path))

    @app.get("/gesund")
    def gesund():
        return {"status": "ok", "monate": len(list(ctx.config.plans_dir.glob("*.json")))}

    @app.route("/anmelden", methods=["GET", "POST"])
    def anmelden():
        weiter = request.args.get("weiter") or url_for("start")
        # Nur eigene Pfade, damit die Seite nicht auf fremde Adressen weiterleitet.
        if not weiter.startswith("/"):
            weiter = url_for("start")

        if request.method == "POST":
            adresse = request.remote_addr or "unbekannt"
            gesperrt = versuche.gesperrt_bis(adresse)
            if gesperrt:
                rest = int(gesperrt - time.monotonic()) + 1
                flash(f"Zu viele Fehlversuche. Bitte {rest} Sekunden warten.", "fehler")
                return render_template("anmeldung.html.j2", weiter=weiter), 429

            eingabe = request.form.get("passwort", "")
            if hmac.compare_digest(eingabe, geheim):
                versuche.erfolg(adresse)
                session.clear()
                session["angemeldet"] = True
                session.permanent = True
                return redirect(weiter)

            versuche.fehlschlag(adresse)
            log.warning("Fehlgeschlagene Anmeldung von %s", adresse)
            flash("Passwort stimmt nicht.", "fehler")

        return render_template("anmeldung.html.j2", weiter=weiter)

    @app.post("/abmelden")
    def abmelden():
        csrf_pruefen()
        session.clear()
        flash("Abgemeldet.", "hinweis")
        return redirect(url_for("anmelden"))

    # -------------------------------------------------------------- Plan

    @app.get("/")
    def start():
        return redirect(url_for("monat_ansehen", monat=_aktueller_monat()))

    @app.get("/monat/<monat>")
    def monat_ansehen(monat: str):
        try:
            kalender.parse_monat(monat)
        except ValueError:
            abort(404)
        plan = plan_holen(monat)
        statistik = kat.planner.statistik(plan) if plan else None
        return render_template(
            "monat.html.j2",
            monat=monat,
            plan=plan,
            statistik=statistik,
            rezepte=kat.rezepte,
            config=ctx.config,
            tauschkarte=_tauschkarte(plan),
            mealie=ctx.config.mealie_konfiguriert,
            voriger=_nachbarmonat(monat, -1),
            naechster=_nachbarmonat(monat, 1),
            heute=date.today(),
        )

    @app.post("/monat/<monat>/speiseplan")
    def monat_nach_mealie(monat: str):
        """Den Monatsplan in Mealies Speiseplan schreiben.

        Der Scheduler macht das beim Erzeugen eines Monats von selbst. Nach
        einem Tausch von Hand steht in Mealie aber noch das alte Gericht -
        dafür dieser Knopf.
        """
        from .mealie import MealieFehler

        csrf_pruefen()
        ziel = url_for("monat_ansehen", monat=monat)
        if plan_holen(monat) is None:
            abort(404)
        if not ctx.config.mealie_konfiguriert:
            flash("Mealie ist nicht eingerichtet (MEALIE_URL, MEALIE_TOKEN).", "fehler")
            return redirect(ziel)
        try:
            with data.PLAN_SPERRE:
                bericht = plan_nach_mealie(ctx, monat=monat)
        except (MealieFehler, RunnerFehler) as exc:
            flash(f"Mealie hat den Speiseplan nicht angenommen: {exc}", "fehler")
            return redirect(ziel)

        geaendert = len(bericht.angelegt) + len(bericht.aktualisiert) + len(bericht.geloescht)
        if geaendert:
            flash(
                f"Speiseplan in Mealie: {len(bericht.angelegt)} neu, "
                f"{len(bericht.aktualisiert)} geändert, {len(bericht.geloescht)} gelöscht.",
                "erfolg",
            )
        else:
            flash("Mealies Speiseplan stand schon richtig.", "hinweis")
        if bericht.fehlende_rezepte:
            flash(
                f"{len(bericht.fehlende_rezepte)} Rezepte fehlen in Mealie – "
                "erst `essensplaner mealie-sync` laufen lassen.",
                "hinweis",
            )
        return redirect(ziel)

    def _tauschkarte(plan: MonthPlan | None) -> dict[str, list[str]]:
        """Zu jedem Platz die Plätze, mit denen er tauschen darf.

        Die Monatsseite lässt Gerichte mit der Maus oder dem Finger auf einen
        anderen Tag ziehen. Welche Tage dabei in Frage kommen, entscheidet
        derselbe Code wie auf der Änderungsseite – die Karte wird hier
        einmal gerechnet und mitgeschickt, damit beim Ziehen sofort zu sehen
        ist, wohin es gehen kann. Der Server prüft es beim Ablegen trotzdem
        noch einmal: die Karte ist eine Anzeige, keine Zusage.
        """
        if plan is None:
            return {}
        return {
            f"{m.datum}_{m.slot}": [
                f"{p.datum}_{p.slot}" for p in kat.planner.tauschpartner(plan, m.datum, m.slot)
            ]
            for m in plan.alle_meals
        }

    @app.post("/monat/<monat>/erzeugen")
    def monat_erzeugen(monat: str):
        csrf_pruefen()
        try:
            kalender.parse_monat(monat)
        except ValueError:
            abort(404)
        with data.PLAN_SPERRE:
            if data.plan_vorhanden(ctx.config.plans_dir, monat):
                flash("Für diesen Monat gibt es bereits einen Plan.", "fehler")
                return redirect(url_for("monat_ansehen", monat=monat))
            try:
                plan = kat.planner.plan_monat(monat)
            except PlanungsFehler as exc:
                flash(f"Kein Plan möglich: {exc}", "fehler")
                return redirect(url_for("monat_ansehen", monat=monat))
            data.save_plan(plan, ctx.config.plans_dir)
        flash(f"Plan für {_monat_titel(monat)} erzeugt.", "erfolg")
        return redirect(url_for("monat_ansehen", monat=monat))

    def _woche_holen(monat: str, freitag: str):
        """Plan und Woche zu einer Freitags-URL, sonst 404."""
        plan = plan_holen(monat)
        if plan is None:
            abort(404)
        try:
            start = date.fromisoformat(freitag)
        except ValueError:
            abort(404)
        woche = plan.woche_ab(start) or plan.woche_fuer(start)
        if woche is None:
            abort(404)
        return plan, woche

    @app.get("/monat/<monat>/woche/<freitag>")
    def woche_ansehen(monat: str, freitag: str):
        """Eine einzelne Woche als Arbeitsfläche.

        Die Monatsseite zeigt vier bis fünf Wochen untereinander – gut für
        den Überblick, unhandlich, wenn man an einer Woche arbeitet. Hier
        steht nur diese eine, dafür mit allem, was dazugehört: was auf der
        Merkliste liegt und wohin es passt, und der Weg zum Einkaufszettel.
        """
        plan, woche = _woche_holen(monat, freitag)
        wochen = plan.weeks
        nummer = next((i for i, w in enumerate(wochen) if w.start == woche.start), 0)

        # Zu jedem vorgemerkten Gericht die Tage dieser Woche, an denen es
        # erlaubt ist. Ohne das muss man jeden Tag einzeln aufmachen, um zu
        # sehen, wo das Gericht aus dem Backlog überhaupt hinkann.
        vorgemerkt = []
        for slug in katalog.lade_merkliste(ctx.config):
            rezept = kat.rezepte.get(slug)
            if rezept is None:
                continue
            plaetze = [
                m
                for m in woche.meals
                if any(r.slug == slug for r in kat.planner.alternativen(plan, m.datum, m.slot))
            ]
            vorgemerkt.append({"rezept": rezept, "plaetze": plaetze})

        return render_template(
            "woche.html.j2",
            monat=monat,
            plan=plan,
            woche=woche,
            nummer=nummer + 1,
            anzahl=len(wochen),
            voriges=wochen[nummer - 1].start if nummer > 0 else None,
            naechstes=wochen[nummer + 1].start if nummer + 1 < len(wochen) else None,
            rezepte=kat.rezepte,
            vorgemerkt=vorgemerkt,
            config=ctx.config,
            heute=date.today(),
        )

    @app.get("/monat/<monat>/woche/<freitag>/einkauf")
    def einkauf(monat: str, freitag: str):
        """Ein Einkaufszettel für diese Woche.

        Früher standen hier drei Listen: Frischware, Vorratszutaten und
        Grundeinkauf. Im Laden läuft man aber einen Weg, nicht drei –
        deshalb jetzt ein Zettel in Ladenreihenfolge. Woher ein Posten
        kommt, steht an der Zeile.

        Was noch zu Hause ist, lässt sich abwählen. Das gilt nur für diesen
        Zettel und wird nicht zum Vorrat: ein Haken, den man einmal setzt,
        soll nicht stillschweigend künftige Einkäufe kürzen.
        """
        _, woche = _woche_holen(monat, freitag)
        zeilen, eigen = shopping.lade_grundeinkauf(ctx.config)
        # Frisch gelesen, nicht der Stand vom Containerstart: der Vorrat
        # wird in der Oberfläche korrigiert und beim Einkauf gebucht.
        bestand = vorrat.zusammen(ctx.config)
        frisch = shopping.frischeliste(woche, kat.rezepte, ctx.zutaten, ctx.config, bestand)
        vorrat_liste = shopping.wochen_pantry_liste(
            woche, kat.rezepte, ctx.zutaten, ctx.config, bestand
        )
        abgewaehlt = shopping.lade_abwahl(ctx.config, woche.start.isoformat())
        extra = shopping.lade_extra(ctx.config, woche.start.isoformat())
        gruppen = shopping.zettel_posten(frisch, vorrat_liste, zeilen, abgewaehlt, extra)
        offen = sum(1 for _, posten in gruppen for p in posten if not p.abgewaehlt)
        return render_template(
            "einkauf.html.j2",
            monat=monat,
            woche=woche,
            gruppen=gruppen,
            offen=offen,
            abgewaehlt=len(abgewaehlt),
            grundeinkauf_eigen=eigen,
            abteilungen=shopping.grundeinkauf_abteilungen(zeilen),
            config=ctx.config,
            fertig=lade_state(ctx.config).get("zettel-fertig") == woche.start.isoformat(),
            mealie=ctx.config.mealie_konfiguriert,
        )

    @app.post("/monat/<monat>/woche/<freitag>/einkauf/ergaenzen")
    def einkauf_ergaenzen(monat: str, freitag: str):
        """Etwas von Hand auf den Zettel schreiben.

        Zwei Wege, weil es zwei Fälle sind: die Grillkohle für dieses eine
        Wochenende gehört auf diesen Zettel, das Klopapier in den Speicher.
        Wer alles in den Speicher legt, hat dort nach drei Monaten eine
        Liste, die niemand mehr liest.
        """
        csrf_pruefen()
        _, woche = _woche_holen(monat, freitag)
        text = request.form.get("text", "")
        abteilung = request.form.get("abteilung", "")
        dauerhaft = request.form.get("dauerhaft") == "1"
        ziel = url_for("einkauf", monat=monat, freitag=freitag)
        try:
            with data.PLAN_SPERRE:
                if dauerhaft:
                    shopping.grundeinkauf_hinzufuegen(ctx.config, text, abteilung)
                else:
                    shopping.extra_hinzufuegen(ctx.config, woche.start.isoformat(), text, abteilung)
        except shopping.EinkaufFehler as exc:
            flash(str(exc), "fehler")
            return redirect(ziel)
        name = " ".join(text.split())
        if dauerhaft:
            flash(f"{name} steht jetzt im Speicher und auf jedem Zettel.", "erfolg")
        else:
            flash(f"{name} steht auf dem Zettel dieser Woche.", "erfolg")
        return redirect(
            f"{ziel}#posten-{shopping.anker(('grund:' if dauerhaft else 'extra:') + name)}"
        )

    @app.post("/monat/<monat>/woche/<freitag>/einkauf/streichen")
    def einkauf_streichen(monat: str, freitag: str):
        """Einen selbst ergänzten Posten wieder vom Zettel nehmen."""
        csrf_pruefen()
        _, woche = _woche_holen(monat, freitag)
        text = request.form.get("text", "")
        with data.PLAN_SPERRE:
            shopping.extra_entfernen(ctx.config, woche.start.isoformat(), text)
        flash(f"{text} steht nicht mehr auf dem Zettel.", "hinweis")
        return redirect(url_for("einkauf", monat=monat, freitag=freitag))

    @app.post("/monat/<monat>/woche/<freitag>/einkauf/umschalten")
    def einkauf_umschalten(monat: str, freitag: str):
        """Einen Posten ab- oder wieder anwählen."""
        csrf_pruefen()
        _, woche = _woche_holen(monat, freitag)
        key = request.form.get("key", "").strip()
        if not key:
            abort(400)
        schluessel = woche.start.isoformat()
        with data.PLAN_SPERRE:
            abgewaehlt = shopping.lade_abwahl(ctx.config, schluessel)
            abgewaehlt.symmetric_difference_update({key})
            shopping.speichere_abwahl(ctx.config, schluessel, abgewaehlt)
        # Aus der Seite heraus kommt nur der neue Zustand zurück. Ohne
        # Neuladen bleibt der Blick da, wo der Finger war – bei dreißig
        # Posten hintereinander ist das der Unterschied zwischen Abhaken
        # und Suchen. Ohne JavaScript bleibt es beim Sprung zum Anker.
        if request.headers.get("Accept") == "application/json":
            return {"abgewaehlt": key in abgewaehlt}
        ziel = url_for("einkauf", monat=monat, freitag=freitag)
        return redirect(f"{ziel}#posten-{shopping.anker(key)}")

    @app.post("/monat/<monat>/woche/<freitag>/einkauf/zuruecksetzen")
    def einkauf_zuruecksetzen(monat: str, freitag: str):
        """Alles wieder auf den Zettel."""
        csrf_pruefen()
        _, woche = _woche_holen(monat, freitag)
        with data.PLAN_SPERRE:
            shopping.speichere_abwahl(ctx.config, woche.start.isoformat(), set())
        flash("Alle Posten stehen wieder auf dem Zettel.", "hinweis")
        return redirect(url_for("einkauf", monat=monat, freitag=freitag))

    @app.post("/monat/<monat>/woche/<freitag>/einkauf/fertig")
    def einkauf_fertig(monat: str, freitag: str):
        """Der Zettel ist geprüft: nach Mealie damit, dann die Angebote dazu.

        Mealie wird sofort beschrieben, damit ein Fehler hier auf der Seite
        steht. Der Angebotsscanner braucht Minuten und läuft deshalb im
        Hintergrund; sein Ergebnis kommt per Push. Der Eintrag im Zustand
        sorgt dafür, dass der Rückfall am Donnerstag nicht noch einmal läuft.
        Erneut tippen überträgt den Zettel noch einmal.
        """
        from .mealie import MealieFehler

        csrf_pruefen()
        _, woche = _woche_holen(monat, freitag)
        ziel = url_for("einkauf", monat=monat, freitag=freitag)
        if not ctx.config.mealie_konfiguriert:
            flash("Mealie ist nicht eingerichtet (MEALIE_URL, MEALIE_TOKEN).", "fehler")
            return redirect(ziel)
        try:
            with data.PLAN_SPERRE:
                bericht = einkauf_nach_mealie(ctx, freitag=woche.start)
                state = lade_state(ctx.config)
                state["mealie-einkauf"] = woche.start.isoformat()
                state["zettel-fertig"] = woche.start.isoformat()
                speichere_state(ctx.config, state)
        except (MealieFehler, RunnerFehler, OSError) as exc:
            log.warning("Zettel fertig: Übertragen fehlgeschlagen: %s", exc)
            flash(f"Mealie hat den Zettel nicht angenommen: {exc}", "fehler")
            return redirect(ziel)

        posten = wochenablauf.posten_aus_bericht(bericht)
        threading.Thread(
            target=wochenablauf.nach_dem_uebertragen,
            args=(woche.start, posten),
            name="nach-dem-uebertragen",
            daemon=True,
        ).start()
        nachsatz = (
            " Die Angebote kommen in ein paar Minuten per Push."
            if wochenablauf.scanner_konfiguriert()
            else ""
        )
        flash(f"Fertig: {posten} Posten stehen in Mealie.{nachsatz}", "erfolg")
        return redirect(ziel)

    @app.get("/monat/<monat>/<datum>/<slot>")
    def tauschen_zeigen(monat: str, datum: str, slot: str):
        plan = plan_holen(monat)
        if plan is None:
            abort(404)
        try:
            tag = date.fromisoformat(datum)
        except ValueError:
            abort(404)
        woche = plan.woche_fuer(tag)
        aktuell = woche.meal(slot) if woche else None
        if aktuell is None:
            abort(404)
        alternativen = kat.planner.alternativen(plan, tag, slot)
        # Die Merkliste wird bei jedem Aufruf frisch gelesen: sie ändert sich
        # beim Tauschen selbst, und zwei offene Tabs sollen nicht auseinander
        # laufen.
        vorgemerkt_slugs = katalog.lade_merkliste(ctx.config)
        moeglich = {r.slug for r in alternativen}
        vorgemerkt = [
            kat.rezepte[s] for s in vorgemerkt_slugs if s in moeglich and s in kat.rezepte
        ]
        vorgemerkt_hier_nicht = [
            kat.rezepte[s]
            for s in vorgemerkt_slugs
            if s not in moeglich and s in kat.rezepte and s != aktuell.recipe_slug
        ]
        return render_template(
            "tauschen.html.j2",
            monat=monat,
            meal=aktuell,
            rezept=kat.rezepte.get(aktuell.recipe_slug),
            alternativen=[r for r in alternativen if r.slug not in vorgemerkt_slugs],
            vorgemerkt=vorgemerkt,
            vorgemerkt_hier_nicht=vorgemerkt_hier_nicht,
            schon_vorgemerkt=aktuell.recipe_slug in vorgemerkt_slugs,
            partner=kat.planner.tauschpartner(plan, tag, slot),
            config=ctx.config,
        )

    @app.post("/monat/<monat>/<datum>/<slot>")
    def tauschen(monat: str, datum: str, slot: str):
        csrf_pruefen()
        try:
            tag = date.fromisoformat(datum)
        except ValueError:
            abort(404)
        neuer_slug = request.form.get("rezept", "")

        with data.PLAN_SPERRE:
            plan = plan_holen(monat)
            if plan is None:
                abort(404)
            bisher = finde_mahlzeit(plan, tag, slot)
            alter_slug = bisher.recipe_slug if bisher else ""
            try:
                geaendert = gericht_tauschen(plan, tag, slot, neuer_slug, kat.planner)
            except AenderungsFehler as exc:
                flash(str(exc), "fehler")
                return redirect(url_for("tauschen_zeigen", monat=monat, datum=datum, slot=slot))
            data.save_plan(geaendert, ctx.config.plans_dir)

        name = kat.rezepte[neuer_slug].name
        log.info("Gericht getauscht: %s %s -> %s", datum, slot, neuer_slug)

        # Was eingeplant wurde, ist von der Merkliste erledigt. Das bisherige
        # Gericht kommt nur auf die Liste, wenn das ausdrücklich angekreuzt
        # war – sonst sammelte sich dort alles an, was je getauscht wurde.
        nachsatz = ""
        if neuer_slug in katalog.lade_merkliste(ctx.config):
            katalog.vergessen(ctx.config, neuer_slug)
            nachsatz = " Von der Merkliste genommen."
        if request.form.get("merken") == "on" and alter_slug in kat.rezepte:
            try:
                katalog.merken(ctx.config, alter_slug)
            except KatalogFehler as exc:
                nachsatz += f" {exc}"
            else:
                nachsatz += f" {kat.rezepte[alter_slug].name} steht jetzt auf der Merkliste."

        flash(f"{slot} am {kalender.formatiere_kurz(tag)}: jetzt {name}.{nachsatz}", "erfolg")
        return redirect(url_for("monat_ansehen", monat=monat) + f"#slot-{datum}-{slot}")

    @app.post("/monat/<monat>/<datum>/<slot>/verschieben")
    def verschieben(monat: str, datum: str, slot: str):
        """Zwei Termine die Plätze tauschen lassen.

        Kein freies Verschieben: ein Slot dürfte dabei nicht leer bleiben.
        Deshalb wechseln immer zwei Gerichte miteinander, und beide müssen
        auf dem neuen Platz erlaubt sein.
        """
        csrf_pruefen()
        try:
            tag = date.fromisoformat(datum)
        except ValueError:
            abort(404)
        zurueck = redirect(url_for("tauschen_zeigen", monat=monat, datum=datum, slot=slot))

        ziel_datum_text, _, ziel_slot = (request.form.get("ziel") or "").partition("_")
        try:
            ziel_tag = date.fromisoformat(ziel_datum_text)
        except ValueError:
            flash("Kein gültiger Tag zum Tauschen ausgewählt.", "fehler")
            return zurueck

        with data.PLAN_SPERRE:
            plan = plan_holen(monat)
            if plan is None:
                abort(404)
            hier = finde_mahlzeit(plan, tag, slot)
            dort = finde_mahlzeit(plan, ziel_tag, ziel_slot)
            try:
                geaendert = plaetze_tauschen(plan, tag, slot, ziel_tag, ziel_slot, kat.planner)
            except AenderungsFehler as exc:
                flash(str(exc), "fehler")
                return zurueck
            data.save_plan(geaendert, ctx.config.plans_dir)

        log.info("Plätze getauscht: %s %s <-> %s %s", datum, slot, ziel_datum_text, ziel_slot)
        flash(
            f"Getauscht: {hier.recipe_name} ist jetzt am "
            f"{kalender.formatiere_kurz(ziel_tag)}, {dort.recipe_name} am "
            f"{kalender.formatiere_kurz(tag)}",
            "erfolg",
        )
        return redirect(url_for("monat_ansehen", monat=monat) + f"#slot-{datum}-{slot}")

    # ---------------------------------------------------------- Merkliste

    @app.get("/merkliste")
    def merkliste():
        slugs = katalog.lade_merkliste(ctx.config)
        return render_template(
            "merkliste.html.j2",
            gerichte=[kat.rezepte[s] for s in slugs if s in kat.rezepte],
            verschwunden=[s for s in slugs if s not in kat.rezepte],
            gestrichen=kat.gestrichen,
            config=ctx.config,
        )

    @app.post("/merkliste/<slug>/merken")
    def merkliste_merken(slug: str):
        csrf_pruefen()
        if slug not in kat.rezepte:
            abort(404)
        try:
            katalog.merken(ctx.config, slug)
        except KatalogFehler as exc:
            flash(str(exc), "fehler")
        else:
            flash(
                f"{kat.rezepte[slug].name} steht auf der Merkliste. "
                "Du findest es beim Ändern eines Tages ganz oben.",
                "erfolg",
            )
        return redirect(request.form.get("weiter") or url_for("merkliste"))

    @app.post("/merkliste/<slug>/vergessen")
    def merkliste_vergessen(slug: str):
        csrf_pruefen()
        katalog.vergessen(ctx.config, slug)
        name = kat.rezepte[slug].name if slug in kat.rezepte else slug
        flash(f"{name} ist nicht mehr vorgemerkt.", "hinweis")
        return redirect(request.form.get("weiter") or url_for("merkliste"))

    # ------------------------------------------------------- Grundeinkauf

    @app.route("/grundeinkauf", methods=["GET", "POST"])
    def grundeinkauf():
        """Was unabhängig vom Plan sowieso mit soll."""
        zeilen, eigen = shopping.lade_grundeinkauf(ctx.config)
        # Wer einmal gespeichert hat, kommt an die Grundnahrungsmittel sonst
        # nicht mehr heran – deshalb der Weg zurück zum Vorschlag. Er füllt
        # nur das Feld; gespeichert wird erst mit dem Knopf.
        vorschlag = request.args.get("vorschlag") == "1"
        if vorschlag:
            zeilen = list(shopping.STANDARD_GRUNDEINKAUF)
            eigen = False
        text = chr(10).join(zeilen)
        if request.method == "POST":
            csrf_pruefen()
            text = request.form.get("zeilen", "")
            try:
                zeilen = shopping.speichere_grundeinkauf(ctx.config, text)
            except shopping.EinkaufFehler as exc:
                flash(str(exc), "fehler")
            else:
                eigen = True
                text = chr(10).join(zeilen)
                flash(f"Grundeinkauf gespeichert: {len(zeilen)} Zeilen.", "erfolg")
        return render_template(
            "grundeinkauf.html.j2",
            text=text,
            gruppen=shopping.grundeinkauf_gruppen(zeilen),
            posten=shopping.grundeinkauf_posten(zeilen),
            abteilungen=shopping.grundeinkauf_abteilungen(zeilen),
            eigen=eigen,
            vorschlag=vorschlag,
            config=ctx.config,
        )

    @app.post("/grundeinkauf/hinzufuegen")
    def grundeinkauf_hinzufuegen():
        """Einen einzelnen Posten in den Speicher legen."""
        csrf_pruefen()
        try:
            with data.PLAN_SPERRE:
                shopping.grundeinkauf_hinzufuegen(
                    ctx.config, request.form.get("text", ""), request.form.get("abteilung", "")
                )
        except shopping.EinkaufFehler as exc:
            flash(str(exc), "fehler")
        else:
            flash(f"{' '.join(request.form.get('text', '').split())} liegt im Speicher.", "erfolg")
        return redirect(url_for("grundeinkauf"))

    @app.post("/grundeinkauf/aendern")
    def grundeinkauf_aendern():
        """Einen Posten umbenennen oder in eine andere Abteilung legen."""
        csrf_pruefen()
        alt = request.form.get("alt", "")
        try:
            with data.PLAN_SPERRE:
                shopping.grundeinkauf_aendern(
                    ctx.config, alt, request.form.get("text", ""), request.form.get("abteilung", "")
                )
        except shopping.EinkaufFehler as exc:
            flash(str(exc), "fehler")
        else:
            flash("Gespeichert.", "erfolg")
        return redirect(url_for("grundeinkauf"))

    @app.post("/grundeinkauf/entfernen")
    def grundeinkauf_entfernen():
        """Einen Posten aus dem Speicher nehmen."""
        csrf_pruefen()
        text = request.form.get("text", "")
        with data.PLAN_SPERRE:
            shopping.grundeinkauf_entfernen(ctx.config, text)
        flash(f"{text} ist nicht mehr im Speicher.", "hinweis")
        return redirect(url_for("grundeinkauf"))

    # ------------------------------------------------------------- Vorrat

    def _menge_lesen(feld: str = "menge") -> float:
        """Eine Mengenangabe aus dem Formular, auch mit Komma."""
        roh = (request.form.get(feld) or "").strip().replace(",", ".")
        try:
            return float(roh or 0)
        except ValueError:
            abort(400, f"{roh!r} ist keine Menge.")

    def _letzter_freitag(wochen: list[str]) -> date | None:
        """Der jüngste gebuchte Freitag, falls es einen lesbaren gibt."""
        tage = []
        for w in wochen:
            try:
                tage.append(date.fromisoformat(w))
            except ValueError:
                continue
        return max(tage) if tage else None

    @app.get("/vorrat")
    def vorrat_ansehen():
        """Was der Einkauf übrig gelassen hat – und was davon stimmt.

        Der Bestand wird gerechnet (gekauft minus verbraucht), und eine
        Rechnung geht auseinander: eine Packung war schon halb leer, etwas
        ist verdorben, etwas stand schon im Regal. Deshalb steht hier jede
        Zahl zum Korrigieren. Geändert wird nur der gebuchte Teil; was in
        ``data/bestand.yaml`` steht, gehört zu den Stammdaten im Repo.
        """
        gebucht = vorrat.lade(ctx.config)
        posten = []
        for slug, (menge, einheit) in gebucht.stand.items():
            zutat = ctx.zutaten.get(slug)
            posten.append(
                {
                    "slug": slug,
                    "name": zutat.name if zutat else slug,
                    "abteilung": zutat.department if zutat else "",
                    "unbekannt": zutat is None,
                    "menge": menge,
                    # Fürs Eingabefeld: 970 statt 970.0, 36.25 bleibt stehen.
                    "feld": f"{menge:g}",
                    "einheit": einheit,
                    "text": units.formatiere(menge, einheit),
                }
            )
        posten.sort(key=lambda p: (p["name"].casefold(), p["slug"]))

        # Nur haltbare Zutaten lassen sich buchen, und was schon im Schrank
        # steht, wird oben geändert statt unten neu angelegt.
        drin = set(gebucht.stand)
        waehlbar = [
            {
                "slug": z.slug,
                "name": z.name,
                "einheit": units.einheit_anzeige(units.basis_einheit(z.pack_unit)),
            }
            for z in sorted(ctx.zutaten.values(), key=lambda z: z.name.casefold())
            if z.is_pantry and z.slug not in drin
        ]
        von_hand = shopping.lade_bestand(ctx.config.data_dir / "bestand.yaml")
        return render_template(
            "vorrat.html.j2",
            posten=posten,
            waehlbar=waehlbar,
            verrechnet_bis=_letzter_freitag(gebucht.gebucht),
            von_hand=[
                {
                    "name": (ctx.zutaten[s].name if s in ctx.zutaten else s),
                    "text": units.formatiere(m, e),
                }
                for s, (m, e) in sorted(von_hand.items())
                if s not in drin
            ],
            config=ctx.config,
        )

    @app.post("/vorrat/aendern")
    def vorrat_aendern():
        """Eine Zahl richtigstellen – oder den Posten aufgebraucht melden."""
        csrf_pruefen()
        slug = (request.form.get("slug") or "").strip()
        menge = _menge_lesen()
        try:
            with data.PLAN_SPERRE:
                vorrat.setze(ctx.config, slug, menge)
                ctx.bestand = vorrat.zusammen(ctx.config)
        except vorrat.VorratFehler as exc:
            flash(str(exc), "fehler")
        else:
            name = ctx.zutaten[slug].name if slug in ctx.zutaten else slug
            if menge > 0:
                flash(f"{name}: {units.formatiere(*ctx.bestand[slug])} im Schrank.", "erfolg")
            else:
                flash(f"{name} ist aufgebraucht.", "hinweis")
        return redirect(url_for("vorrat_ansehen"))

    @app.post("/vorrat/anlegen")
    def vorrat_anlegen():
        """Etwas eintragen, das der Einkauf nicht mitbekommen hat."""
        csrf_pruefen()
        slug = (request.form.get("slug") or "").strip()
        zutat = ctx.zutaten.get(slug)
        if zutat is None or not zutat.is_pantry:
            flash("Nur haltbare Zutaten aus den Stammdaten lassen sich eintragen.", "fehler")
            return redirect(url_for("vorrat_ansehen"))
        menge = _menge_lesen()
        try:
            with data.PLAN_SPERRE:
                vorrat.setze(ctx.config, slug, menge, units.basis_einheit(zutat.pack_unit))
                ctx.bestand = vorrat.zusammen(ctx.config)
        except vorrat.VorratFehler as exc:
            flash(str(exc), "fehler")
        else:
            flash(f"{zutat.name} steht im Schrank.", "erfolg")
        return redirect(url_for("vorrat_ansehen"))

    @app.post("/vorrat/leeren")
    def vorrat_leeren():
        """Nach einer Inventur: alles auf null, die Buchungen bleiben."""
        csrf_pruefen()
        with data.PLAN_SPERRE:
            vorrat.leere(ctx.config)
            ctx.bestand = vorrat.zusammen(ctx.config)
        flash("Der Schrank steht auf null. Der nächste Einkauf rechnet von hier weiter.", "hinweis")
        return redirect(url_for("vorrat_ansehen"))

    # ---------------------------------------------------------- Rezepte

    def _zutaten_ansicht(rezept, variante: str | None):
        """Zutatenzeilen einer Variante, fertig formatiert."""
        zeilen = []
        for zeile in rezept.zutaten_fuer(variante):
            zutat = ctx.zutaten.get(zeile.item)
            zeilen.append(
                {
                    "menge": units.formatiere_rezept(zeile.qty, zeile.unit),
                    "name": zutat.name if zutat else zeile.item,
                    "abteilung": zutat.department if zutat else "?",
                    "optional": zeile.optional,
                    "hinweis": zeile.hinweis,
                }
            )
        return zeilen

    @app.get("/rezepte")
    def rezepte_liste():
        suche = (request.args.get("q") or "").strip().casefold()
        alle = sorted(kat.rezepte.values(), key=lambda r: r.name.lower())
        if suche:
            alle = [r for r in alle if suche in r.name.casefold() or suche in r.slug]
        return render_template(
            "rezepte.html.j2",
            rezepte=alle,
            gesamt=len(kat.rezepte),
            gestrichen=kat.gestrichen,
            eigene=kat.eigene,
            vorgemerkt=set(katalog.lade_merkliste(ctx.config)),
            abgelehnt=kat.planner.abgelehnt,
            suche=request.args.get("q") or "",
            config=ctx.config,
        )

    @app.route("/rezepte/neu", methods=["GET", "POST"])
    def rezept_neu():
        formular = {
            "name": "",
            "slots": [],
            "prep_minutes": "30",
            "base_servings": "4",
            "tags": "",
            "core": False,
            "zutaten": "",
            "schritte": "",
        }
        if request.method == "POST":
            csrf_pruefen()
            formular = {
                "name": request.form.get("name", ""),
                "slots": request.form.getlist("slots"),
                "prep_minutes": request.form.get("prep_minutes", "30"),
                "base_servings": request.form.get("base_servings", "4"),
                "tags": request.form.get("tags", ""),
                "core": request.form.get("core") == "on",
                "zutaten": request.form.get("zutaten", ""),
                "schritte": request.form.get("schritte", ""),
            }
            try:
                rezept = katalog.rezept_bauen(
                    name=formular["name"],
                    slots=formular["slots"],
                    zutaten_text=formular["zutaten"],
                    schritte_text=formular["schritte"],
                    zutaten=ctx.zutaten,
                    prep_minutes=int(formular["prep_minutes"] or 0),
                    base_servings=int(formular["base_servings"] or 0),
                    core=formular["core"],
                    tags=formular["tags"],
                )
                if rezept.slug in kat.rezepte:
                    raise KatalogFehler(
                        f"Es gibt schon ein Rezept mit dem Kurznamen {rezept.slug!r}."
                    )
                # Dieselbe Prüfung wie beim Laden der Stammdaten: ein Rezept,
                # das eine harte Regel bricht, kommt gar nicht erst ins Volume.
                fehler = nur_fehler(pruefe_rezept(rezept, ctx.zutaten, ctx.config))
                if fehler:
                    raise KatalogFehler("; ".join(f.nachricht for f in fehler))
                katalog.speichere_eigenes(ctx.config, rezept)
                kat.neu_laden()
            except (KatalogFehler, ValueError) as exc:
                flash(str(exc), "fehler")
            else:
                flash(f"{rezept.name} angelegt.", "erfolg")
                return redirect(url_for("rezept_ansehen", slug=rezept.slug))

        return render_template(
            "rezept_neu.html.j2",
            formular=formular,
            slots=list(ctx.config.slot_namen),
            zutaten=sorted(ctx.zutaten.values(), key=lambda z: z.name.lower()),
            config=ctx.config,
        )

    @app.get("/rezepte/<slug>")
    def rezept_ansehen(slug: str):
        rezept = kat.rezepte.get(slug)
        if rezept is None:
            abort(404)
        varianten = [
            {
                "name": "basis",
                "hinweis": "",
                "zutaten": _zutaten_ansicht(rezept, None),
                "steps": list(rezept.steps),
                "protein": rezept.protein_fuer(None),
            }
        ]
        for name in sorted(rezept.variants):
            varianten.append(
                {
                    "name": name,
                    "hinweis": rezept.variants[name].hinweis,
                    "zutaten": _zutaten_ansicht(rezept, name),
                    "steps": list(rezept.steps_fuer(name)),
                    "protein": rezept.protein_fuer(name),
                }
            )
        return render_template(
            "rezept.html.j2",
            rezept=rezept,
            varianten=varianten,
            ist_gestrichen=slug in kat.gestrichen,
            ist_eigenes=slug in kat.eigene,
            ist_vorgemerkt=slug in katalog.lade_merkliste(ctx.config),
            probleme=[i.nachricht for i in kat.planner.abgelehnt.get(slug, [])],
            config=ctx.config,
        )

    @app.post("/rezepte/<slug>/streichen")
    def rezept_streichen(slug: str):
        csrf_pruefen()
        if slug not in kat.rezepte:
            abort(404)
        katalog.streichen(ctx.config, slug)
        kat.neu_laden()
        log.info("Rezept gestrichen: %s", slug)
        flash(
            f"{kat.rezepte[slug].name} wird nicht mehr eingeplant. "
            "Bestehende Pläne bleiben, wie sie sind.",
            "erfolg",
        )
        return redirect(url_for("rezept_ansehen", slug=slug))

    @app.post("/rezepte/<slug>/aufnehmen")
    def rezept_aufnehmen(slug: str):
        csrf_pruefen()
        if slug not in kat.rezepte:
            abort(404)
        katalog.aufnehmen(ctx.config, slug)
        kat.neu_laden()
        flash(f"{kat.rezepte[slug].name} wird wieder eingeplant.", "erfolg")
        return redirect(url_for("rezept_ansehen", slug=slug))

    @app.post("/rezepte/<slug>/loeschen")
    def rezept_loeschen(slug: str):
        csrf_pruefen()
        if slug not in kat.eigene:
            # Rezepte aus dem Repo liegen schreibgeschützt im Image; für sie
            # ist Streichen der einzige Weg.
            abort(404)
        name = kat.rezepte[slug].name
        katalog.loesche_eigenes(ctx.config, slug)
        katalog.aufnehmen(ctx.config, slug)
        katalog.vergessen(ctx.config, slug)
        kat.neu_laden()
        log.info("Eigenes Rezept gelöscht: %s", slug)
        flash(f"{name} wurde gelöscht.", "erfolg")
        return redirect(url_for("rezepte_liste"))

    @app.errorhandler(404)
    def nicht_gefunden(_):
        return render_template("fehler.html.j2", code=404, text="Seite gibt es nicht."), 404

    @app.errorhandler(400)
    def falsche_anfrage(exc):
        text = getattr(exc, "description", "Anfrage nicht verstanden.")
        return render_template("fehler.html.j2", code=400, text=text), 400

    return app


def starte(ctx: Kontext, port: int | None = None) -> None:
    """Die Oberfläche mit einem richtigen WSGI-Server ausliefern.

    Flasks eingebauter Server ist ausdrücklich nicht für den Betrieb
    gedacht; waitress ist reines Python und läuft deshalb auch auf ARM
    ohne Übersetzen.
    """
    from waitress import serve as waitress_serve

    app = erstelle_app(ctx)
    p = port or web_port()
    log.info("Weboberfläche auf Port %d, gestartet %s", p, datetime.now().isoformat(" ", "seconds"))
    waitress_serve(app, host="0.0.0.0", port=p, threads=4, ident="Essensplaner")
