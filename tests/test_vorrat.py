"""Der gebuchte Vorrat: gekauft minus verbraucht, Woche für Woche.

Spec 5.3. Hier wird nichts an Mealie geschickt – der Bericht, aus dem
gebucht wird, ist von Hand gebaut. Der Plan-Ordner liegt in tmp_path.
"""

from __future__ import annotations

import copy

import pytest

from essensplaner import data, runner, shopping, vorrat
from essensplaner.mealie_einkauf import EinkaufBericht
from essensplaner.runner import Kontext

FREITAG = "2026-12-04"


@pytest.fixture
def tmp_config(config, tmp_path, monkeypatch):
    monkeypatch.setenv("ESSENSPLANER_PLANS_DIR", str(tmp_path / "plans"))
    return copy.deepcopy(config)


@pytest.fixture
def ctx(tmp_config, rezepte, zutaten):
    return Kontext(config=tmp_config, zutaten=zutaten, rezepte=rezepte, bestand={})


# ------------------------------------------------------------------ Buchen


def test_was_uebrig_bleibt_steht_im_schrank():
    """50-g-Dose gekauft, 10 g gebraucht: 40 g bleiben."""
    bestand = vorrat.Bestand()
    assert vorrat.buche(
        bestand, FREITAG, verbraucht={"paprika": (10, "g")}, gekauft={"paprika": (50, "g")}
    )
    assert bestand.stand == {"paprika": (40.0, "g")}
    assert bestand.gebucht == [FREITAG]


def test_verbrauch_ohne_einkauf_leert_den_schrank():
    bestand = vorrat.Bestand(stand={"paprika": (25.0, "g")})
    vorrat.buche(bestand, FREITAG, verbraucht={"paprika": (10, "g")}, gekauft={})
    assert bestand.stand == {"paprika": (15.0, "g")}


def test_der_bestand_wird_nie_negativ():
    """Wurde nicht gekauft, was gebraucht war, hat der Haushalt improvisiert."""
    bestand = vorrat.Bestand(stand={"paprika": (5.0, "g")})
    vorrat.buche(bestand, FREITAG, verbraucht={"paprika": (40, "g")}, gekauft={})
    assert "paprika" not in bestand.stand


def test_eine_woche_wird_nur_einmal_gebucht():
    """Der Sync läuft öfter, als eingekauft wird."""
    bestand = vorrat.Bestand()
    vorrat.buche(bestand, FREITAG, {"paprika": (10, "g")}, {"paprika": (50, "g")})
    assert vorrat.buche(bestand, FREITAG, {"paprika": (10, "g")}, {"paprika": (50, "g")}) is False
    assert bestand.stand == {"paprika": (40.0, "g")}


def test_unpassende_einheiten_werden_nicht_gebucht():
    """Stück gegen Gramm: lieber nichts buchen als eine Zahl erfinden."""
    bestand = vorrat.Bestand(stand={"eier": (6.0, "Stk")})
    vorrat.buche(bestand, FREITAG, verbraucht={"eier": (200, "g")}, gekauft={})
    assert bestand.stand == {"eier": (6.0, "Stk")}
    # Die Woche selbst gilt trotzdem als erledigt.
    assert bestand.gebucht == [FREITAG]


def test_loeffelmengen_kommen_in_der_basiseinheit_an():
    """1 TL Salz sind 6 g – gebucht wird in der Basiseinheit."""
    bestand = vorrat.Bestand()
    vorrat.buche(bestand, FREITAG, verbraucht={}, gekauft={"salz": (1, "kg")})
    assert bestand.stand == {"salz": (1000.0, "g")}


def test_das_gedaechtnis_bleibt_begrenzt():
    bestand = vorrat.Bestand()
    for nummer in range(vorrat.WOCHEN_IM_GEDAECHTNIS + 5):
        vorrat.buche(bestand, f"woche-{nummer:03d}", {}, {})
    assert len(bestand.gebucht) == vorrat.WOCHEN_IM_GEDAECHTNIS
    assert bestand.gebucht[-1] == f"woche-{vorrat.WOCHEN_IM_GEDAECHTNIS + 4:03d}"


# ------------------------------------------------------------ Datei lesen


def test_gespeichertes_kommt_zurueck(tmp_config):
    bestand = vorrat.Bestand(stand={"paprika": (40.0, "g")}, gebucht=[FREITAG])
    datei = vorrat.speichere(tmp_config, bestand)
    assert datei == vorrat.pfad(tmp_config)
    gelesen = vorrat.lade(tmp_config)
    assert gelesen.stand == {"paprika": (40.0, "g")}
    assert gelesen.gebucht == [FREITAG]


def test_ohne_datei_ist_der_schrank_leer(tmp_config):
    assert vorrat.lade(tmp_config).stand == {}


def test_kaputte_datei_bricht_nichts_ab(tmp_config):
    pfad = vorrat.pfad(tmp_config)
    pfad.parent.mkdir(parents=True, exist_ok=True)
    pfad.write_text("{kein json", encoding="utf-8")
    assert vorrat.lade(tmp_config).stand == {}


def test_der_kontext_zieht_den_gebuchten_vorrat_mit(tmp_config):
    """Gebuchtes und von Hand Gepflegtes landen in derselben Rechnung."""
    vorrat.speichere(tmp_config, vorrat.Bestand(stand={"paprikapulver_edelsuess": (40.0, "g")}))
    ctx = Kontext.laden(tmp_config, streng=False)
    assert ctx.bestand.get("paprikapulver_edelsuess") == (40.0, "g")


# -------------------------------------------------- Buchen nach dem Sync


def _bericht(woche_iso: str, gekauft: list[dict[str, str]]) -> EinkaufBericht:
    bericht = EinkaufBericht()
    bericht.abgelaufen = {woche_iso}
    bericht.gekauft = gekauft
    return bericht


def test_abgelaufene_woche_wird_aus_dem_plan_verrechnet(ctx):
    """Verbraucht wurde, was im Plan stand – nicht, was auf dem Zettel stand."""
    plan = ctx.planner().plan_monat("2026-12", seed=3)
    data.save_plan(plan, ctx.config.plans_dir)
    woche = plan.weeks[0]
    bedarf = shopping.pantry_bedarf(woche, ctx.rezepte, ctx.zutaten, ctx.config)
    slug, (menge, einheit) = sorted(bedarf.items())[0]
    woche_iso = woche.start.isoformat()

    gebucht = runner.vorrat_buchen(
        ctx,
        _bericht(
            woche_iso,
            [
                {
                    "essensplaner_slug": slug,
                    "essensplaner_woche": woche_iso,
                    "essensplaner_menge": str(menge + 100),
                    "essensplaner_einheit": einheit,
                }
            ],
        ),
    )
    assert gebucht == [woche_iso]
    assert vorrat.lade(ctx.config).stand[slug] == (100.0, einheit)


def test_nicht_abgehaktes_landet_nicht_im_schrank(ctx):
    """Was nicht abgehakt war, wurde nicht gekauft."""
    plan = ctx.planner().plan_monat("2026-12", seed=3)
    data.save_plan(plan, ctx.config.plans_dir)
    woche_iso = plan.weeks[0].start.isoformat()

    assert runner.vorrat_buchen(ctx, _bericht(woche_iso, [])) == [woche_iso]
    assert vorrat.lade(ctx.config).stand == {}


def test_frischware_wird_nicht_gebucht(ctx):
    """Ein halbes Kilo Tomaten liegt nächste Woche nicht mehr im Kühlschrank."""
    plan = ctx.planner().plan_monat("2026-12", seed=3)
    data.save_plan(plan, ctx.config.plans_dir)
    woche_iso = plan.weeks[0].start.isoformat()
    frisch = next(slug for slug, z in ctx.zutaten.items() if not z.is_pantry)

    runner.vorrat_buchen(
        ctx,
        _bericht(
            woche_iso,
            [
                {
                    "essensplaner_slug": frisch,
                    "essensplaner_woche": woche_iso,
                    "essensplaner_menge": "1000",
                    "essensplaner_einheit": "g",
                }
            ],
        ),
    )
    assert frisch not in vorrat.lade(ctx.config).stand


def test_ohne_plan_wird_nicht_gebucht(ctx):
    """Ohne Verbrauchszahl bleibt der Einkauf ungebucht, nicht halb gebucht."""
    gebucht = runner.vorrat_buchen(
        ctx,
        _bericht(
            "2026-12-04",
            [
                {
                    "essensplaner_slug": "salz",
                    "essensplaner_woche": "2026-12-04",
                    "essensplaner_menge": "500",
                    "essensplaner_einheit": "g",
                }
            ],
        ),
    )
    assert gebucht == []
    assert not vorrat.pfad(ctx.config).exists()


def test_ohne_abgelaufene_woche_wird_nichts_geschrieben(ctx):
    assert runner.vorrat_buchen(ctx, EinkaufBericht()) == []
    assert not vorrat.pfad(ctx.config).exists()
