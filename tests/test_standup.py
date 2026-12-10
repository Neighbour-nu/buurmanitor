"""Standup: het dagelijkse gesprek met Iris (opening, voorstellen, lessen en de samenvatting).

Claude is nagebootst. De schermtests draaien alleen met TEST_DATABASE_URL.
Draaien in een eigen proces: python -m pytest tests/test_standup.py (zie tests/alles.sh).
"""
import datetime as dt
import os

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql://niemand@localhost/niets"))
os.environ.pop("POLITIEK_DATABASE_URL", None)
os.environ.pop("ZEROHERO_DATABASE_URL", None)
os.environ["PROXY_GEHEIM"] = "test-geheim"
os.environ["BUURMANITOR_PLANNER"] = "0"
os.environ["PORTAL_HOST"] = "buurmanitor.neighbour.nu"
os.environ["KLUIS_SLEUTEL"] = "x5uAUzkCJN3hNJmsXBi9zLvb2Bw7l2X1z0hYwW9U6Ck="

import pytest  # noqa: E402

from app import standup  # noqa: E402
from app.kern import config  # noqa: E402

TZ = config.TZ
DB = bool(os.environ.get("TEST_DATABASE_URL"))
KOP = {"Remote-User": "martijn", "X-Proxy-Geheim": "test-geheim"}
FORM = KOP | {"Origin": "https://buurmanitor.neighbour.nu"}


def test_aan_de_beurt():
    inst = dict(standup.STANDAARD)
    ma = dt.datetime(2026, 12, 7, 8, 40, tzinfo=TZ)  # maandag
    assert standup.aan_de_beurt(inst, ma, None)
    assert not standup.aan_de_beurt(inst, ma.replace(hour=8, minute=0), None)  # te vroeg
    assert not standup.aan_de_beurt(inst, ma.replace(hour=13), None)  # te laat (na vier uur)
    assert not standup.aan_de_beurt(inst, ma, {"id": 1})  # er is er al een
    assert not standup.aan_de_beurt(inst, ma + dt.timedelta(days=5), None)  # zaterdag
    assert not standup.aan_de_beurt(inst | {"standup_aan": "0"}, ma, None)
    assert standup.aan_de_beurt(inst | {"standup_tijd": "07:15", "standup_dagen": "5"}, (ma + dt.timedelta(days=5)).replace(hour=7, minute=20), None)
    assert standup.tijd_van({"standup_tijd": "kapot"}) == dt.time(8, 30) and standup.dagen_van({"standup_dagen": "1,9,x,3"}) == {1, 3}


def test_uit_antwoord():
    tekst, voorstellen, lessen, samenvatting = standup.uit_antwoord(
        'Goed plan.\n<taak>{"titel": "Raadsvragen sturen", "prio": "hoog"}</taak>\n<wijzig>{"id": 7, "status": "actief"}</wijzig>\n'
        '<wijzig>{"id": 99, "status": "actief"}</wijzig>\n<les>Noem de server alleen als er iets mis is.</les>\n'
        '<samenvatting>\n- Raadsvragen vandaag de deur uit\n- Om 14.00 bellen met de griffie\n</samenvatting>', {7})
    assert [v["soort"] for v in voorstellen] == ["nieuw", "wijzig"] and voorstellen[1]["taak_id"] == 7
    assert lessen == ["Noem de server alleen als er iets mis is."]
    assert samenvatting == "- Raadsvragen vandaag de deur uit\n- Om 14.00 bellen met de griffie"
    assert tekst == "Goed plan.\n\nDe afspraken van vandaag:\n- Raadsvragen vandaag de deur uit\n- Om 14.00 bellen met de griffie"


@pytest.fixture(scope="module")
def klant():
    if not DB:
        pytest.skip("geen TEST_DATABASE_URL")
    from fastapi.testclient import TestClient  # pylint: disable=import-outside-toplevel
    from app import main  # pylint: disable=import-outside-toplevel
    with TestClient(main.app) as k:
        yield k


def test_standup_gesprek(klant, monkeypatch):
    from app.kern import claude, db, meldingen  # pylint: disable=import-outside-toplevel
    gevraagd, antwoorden = [], [
        'Goedemorgen. Vandaag heb je om 10.00 de commissie en de raadsvragen moeten af. Wat is voor jou vandaag het belangrijkste?',
        'Helder, dan zet ik de raadsvragen klaar.\n<taak>{"titel": "Raadsvragen versturen", "prio": "hoog", "status": "actief"}</taak>\n'
        '<les>Begin de standup altijd met de afspraken van vandaag.</les>',
        'Dan ronden we af.\n<samenvatting>\n- Raadsvragen versturen voor de lunch\n</samenvatting>']

    def nep(c, persona, systeem, berichten, model=None, max_tokens=2000, timeout=120, inspanning="low", hulpmiddelen=None, uitvoeren=None):
        assert hulpmiddelen[0]["name"] == "agenda_zoeken" and callable(uitvoeren)
        gevraagd.append((persona, systeem, berichten))
        return antwoorden[len(gevraagd) - 1]
    monkeypatch.setattr(claude, "gesprek", nep)
    with db.pool.connection() as c:
        c.execute("DELETE FROM standups")
        c.execute("DELETE FROM instellingen WHERE sleutel LIKE 'standup_%'")
        c.execute("DELETE FROM takenbord WHERE titel = 'Raadsvragen versturen'")
        c.execute("DELETE FROM iris_lessen WHERE bron = 'standup'")
    assert "☕ Standup" in klant.get("/", headers=KOP).text
    pagina = klant.get("/standup", headers=KOP).text
    assert "Begin de standup" in pagina and 'action="/standup/begin"' in pagina
    assert klant.post("/standup/begin", headers=KOP).status_code == 403
    pagina = klant.post("/standup/begin", headers=FORM).text
    persona, systeem, berichten = gevraagd[0]
    assert persona == "iris" and "# De standup" in systeem and "# Het takenbord met nummers" in systeem
    assert berichten == [{"role": "user", "content": standup.BEGIN}]
    assert "Wat is voor jou vandaag het belangrijkste?" in pagina and 'id="praatstand"' in pagina
    assert "☕ Begin de standup" in klant.get("/", headers=KOP).text  # op Vandaag: Iris staat klaar
    # Martijn antwoordt (getypt of ingesproken); Iris zet een taak en een les klaar
    pagina = klant.post("/standup", headers=FORM, data={"tekst": "De raadsvragen, die moeten echt vandaag weg."}).text
    assert gevraagd[1][2][0]["content"] == standup.BEGIN and gevraagd[1][2][-1]["content"] == "De raadsvragen, die moeten echt vandaag weg."
    assert "Nieuwe taak: Raadsvragen versturen" in pagina and "Begin de standup altijd met de afspraken van vandaag." in pagina
    assert "Alles uitvoeren" in pagina and "<les>" not in pagina
    assert "☕ Verder met de standup" in klant.get("/", headers=KOP).text
    with db.pool.connection() as c:
        les = c.execute("SELECT id FROM standup_lessen WHERE status = 'open'").fetchone()
    r = klant.post(f"/standup/les/{les['id']}", headers=FORM, data={"actie": "doe", "tekst": "Begin altijd met de afspraken van vandaag."})
    assert "Onthouden." in r.text
    r = klant.post("/standup/alles", headers=FORM)
    assert "1 voorstellen uitgevoerd." in r.text and "✓ Taak &#39;Raadsvragen versturen&#39;" in r.text
    with db.pool.connection() as c:
        assert c.execute("SELECT prio FROM takenbord WHERE titel = 'Raadsvragen versturen'").fetchone()["prio"] == "hoog"
        assert c.execute("SELECT tekst FROM iris_lessen WHERE bron = 'standup'").fetchone()["tekst"] == "Begin altijd met de afspraken van vandaag."
    # Afronden: de samenvatting komt op Vandaag en gaat mee naar de volgende standup
    pagina = klant.post("/standup", headers=FORM, data={"tekst": "", "afronden": "1"}).text
    assert gevraagd[2][2][-1]["content"] == standup.AFRONDEN and "Afgesproken" in pagina and "Raadsvragen versturen voor de lunch" in pagina
    vandaag = klant.get("/", headers=KOP).text
    assert "Standup gedaan" in vandaag and "Raadsvragen versturen voor de lunch" in vandaag
    with db.pool.connection() as c:
        c.execute("UPDATE standups SET datum = datum - 1")  # de standup van gisteren
        weet, _ = standup.context(c, dt.datetime.now(TZ))
    assert "Wat jullie in de vorige standup" in weet and "Raadsvragen versturen voor de lunch" in weet
    assert "Eerdere standups (1)" in klant.get("/standup", headers=KOP).text
    # de planner zet hem klaar en stuurt een seintje
    gestuurd = []
    monkeypatch.setattr(meldingen, "telegram", lambda tekst: gestuurd.append(tekst) or True)
    monkeypatch.setattr(standup, "aan_de_beurt", lambda inst, nu, er: er is None)
    antwoorden.append("Goedemorgen, vandaag is het rustig. Waar wil je mee beginnen?")
    with db.pool.connection() as c:
        assert standup.taak_standup(c) == "standup klaargezet"
        assert standup.taak_standup(c) == "niet aan de beurt"
    assert gestuurd[0].startswith("☕ Goedemorgen! Je standup met Iris staat klaar.") and "https://buurmanitor.neighbour.nu/standup" in gestuurd[0]
    # instellingen
    r = klant.post("/standup/instellingen", headers=FORM, data={"aan": "1", "tijd": "07:45", "dag0": "1", "dag2": "1"})
    assert "Opgeslagen." in r.text
    with db.pool.connection() as c:
        assert standup.instellingen(c) | {} == standup.STANDAARD | {"standup_tijd": "07:45", "standup_dagen": "0,2", "standup_telegram": "0"}
    assert "Geef een tijd als 08:30." in klant.post("/standup/instellingen", headers=FORM, data={"tijd": "kwart over acht"}).text
