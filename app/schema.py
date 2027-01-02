"""Databaseschema van Buurmanitor (de kern en de assistent).

Politiek (Promonitor) en ZEROHERO (de Doellijn) hebben hun eigen database; die tabellen staan hier niet.
Migraties draaien bij elke start en zijn veilig om opnieuw uit te voeren.
"""
from .kern import tekst

def _vera_bronnen(stroom="overig"):
    """De standaardbronnen van Vera één keer klaarzetten (een vlag in instellingen onthoudt dat het gebeurd is)."""
    from .vera.nieuws import STANDAARD_BRONNEN, STANDAARD_LANDELIJK  # pylint: disable=import-outside-toplevel
    lijst, vlag = (STANDAARD_BRONNEN, "vera_bronnen_klaargezet") if stroom == "overig" else (STANDAARD_LANDELIJK, "vera_landelijk_klaargezet")
    waarden = ", ".join("(" + ", ".join("'" + x.replace("'", "''") + "'" for x in b) + ")" for b in lijst)
    kolommen, extra = ("naam, url, soort, rubriek", "") if stroom == "overig" else ("naam, url, soort, rubriek, stroom", ", 'landelijk'")
    return f"""WITH vlag AS (INSERT INTO instellingen (sleutel, waarde) VALUES ('{vlag}', '1')
                             ON CONFLICT (sleutel) DO NOTHING RETURNING 1)
               INSERT INTO vera_bronnen ({kolommen}) SELECT *{extra} FROM (VALUES {waarden}) AS v(naam, url, soort, rubriek)
               WHERE EXISTS (SELECT 1 FROM vlag)"""


def _jesse_bronnen():
    """De standaardbronnen van Jesse één keer klaarzetten."""
    from .jesse.luisteren import STANDAARD_BRONNEN  # pylint: disable=import-outside-toplevel
    waarden = ", ".join("(" + ", ".join("'" + x.replace("'", "''") + "'" for x in b) + ")" for b in STANDAARD_BRONNEN)
    return f"""WITH vlag AS (INSERT INTO instellingen (sleutel, waarde) VALUES ('jesse_bronnen_klaargezet', '1')
                             ON CONFLICT (sleutel) DO NOTHING RETURNING 1)
               INSERT INTO jesse_bronnen (naam, soort, adres, stroom) SELECT * FROM (VALUES {waarden}) AS v(naam, soort, adres, stroom)
               WHERE EXISTS (SELECT 1 FROM vlag)"""


MIGRATIES = [
    """CREATE TABLE IF NOT EXISTS instellingen (
        sleutel text PRIMARY KEY,
        waarde text,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Planner: één regel per taak. bezig_sinds wordt bij het opstarten leeggemaakt.
    """CREATE TABLE IF NOT EXISTS taken (
        naam text PRIMARY KEY,
        laatst timestamptz,
        resultaat text,
        fout text,
        bezig_sinds timestamptz)""",
    "ALTER TABLE taken ADD COLUMN IF NOT EXISTS duur_ms int",  # hoe lang de taak de laatste keer duurde
    # Meldingen: urgent, belangrijk of normaal. sleutel voorkomt dat dezelfde melding twee keer komt.
    """CREATE TABLE IF NOT EXISTS meldingen (
        id serial PRIMARY KEY,
        tijd timestamptz NOT NULL DEFAULT now(),
        niveau text NOT NULL CHECK (niveau IN ('urgent', 'belangrijk', 'normaal')),
        bron text NOT NULL,
        titel text NOT NULL,
        tekst text NOT NULL DEFAULT '',
        link text NOT NULL DEFAULT '',
        sleutel text UNIQUE,
        gelezen boolean NOT NULL DEFAULT false)""",
    "CREATE INDEX IF NOT EXISTS meldingen_open ON meldingen (gelezen, id DESC)",
    # Wat Martijn met een melding deed: open (nog te doen), opgelost (afgevinkt), archief of verwijderd. Verwijderen
    # bewaart de regel (in de prullenbak), zodat dezelfde melding met dezelfde sleutel niet opnieuw verschijnt.
    "ALTER TABLE meldingen ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'open'",
    "ALTER TABLE meldingen ADD COLUMN IF NOT EXISTS afgehandeld timestamptz",
    "CREATE INDEX IF NOT EXISTS meldingen_status ON meldingen (status, id DESC)",
    # Verbruik van Claude, per aanroep.
    """CREATE TABLE IF NOT EXISTS claude_gebruik (
        id serial PRIMARY KEY,
        tijd timestamptz NOT NULL DEFAULT now(),
        persona text NOT NULL,
        model text NOT NULL,
        invoer int NOT NULL DEFAULT 0,
        uitvoer int NOT NULL DEFAULT 0,
        kosten_eur numeric(10, 5) NOT NULL DEFAULT 0)""",
    # Gesprekken met de persona's.
    """CREATE TABLE IF NOT EXISTS gesprekken (
        id serial PRIMARY KEY,
        persona text NOT NULL,
        titel text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS gesprek_berichten (
        id serial PRIMARY KEY,
        gesprek_id int NOT NULL REFERENCES gesprekken(id) ON DELETE CASCADE,
        rol text NOT NULL CHECK (rol IN ('user', 'assistant')),
        tekst text NOT NULL,
        tijd timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS gesprek_berichten_gesprek ON gesprek_berichten (gesprek_id, id)",
    # Gesprekken kun je archiveren (uit de lijst, wel terug te halen) of verwijderen.
    "ALTER TABLE gesprekken ADD COLUMN IF NOT EXISTS gearchiveerd boolean NOT NULL DEFAULT false",
    # Logboek: wat een persona deed of voorstelde, en wat Martijn besloot.
    """CREATE TABLE IF NOT EXISTS logboek (
        id serial PRIMARY KEY,
        tijd timestamptz NOT NULL DEFAULT now(),
        persona text NOT NULL,
        actie text NOT NULL,
        details jsonb)""",
    # ---------- Clara (fase 3) ----------
    # Een koppeling is één account of agendalink. geheim: versleuteld refresh-token (Google, Microsoft) of de geheime
    # ICS-link. agendas: per agenda id, naam, aan/uit en domein. Afspraken zelf blijven in Google en Outlook leidend;
    # agenda_items is een kopie van het venster dat Clara bekijkt.
    """CREATE TABLE IF NOT EXISTS agenda_koppelingen (
        id serial PRIMARY KEY,
        soort text NOT NULL CHECK (soort IN ('google', 'microsoft', 'ics', 'raad')),
        naam text NOT NULL,
        account text NOT NULL DEFAULT '',
        tenant text NOT NULL DEFAULT '',
        domein text NOT NULL DEFAULT 'prive',
        geheim text,
        schrijven boolean NOT NULL DEFAULT false,
        agendas jsonb NOT NULL DEFAULT '[]',
        schrijfagenda text NOT NULL DEFAULT '',
        actief boolean NOT NULL DEFAULT true,
        laatst timestamptz,
        fout text,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS agenda_items (
        id bigserial PRIMARY KEY,
        koppeling_id int NOT NULL REFERENCES agenda_koppelingen(id) ON DELETE CASCADE,
        agenda_id text NOT NULL DEFAULT '',
        extern_id text NOT NULL,
        domein text NOT NULL DEFAULT '',
        ical_uid text NOT NULL DEFAULT '',
        titel text NOT NULL DEFAULT '',
        locatie text NOT NULL DEFAULT '',
        start timestamptz NOT NULL,
        eind timestamptz NOT NULL,
        heledag boolean NOT NULL DEFAULT false,
        status text NOT NULL DEFAULT 'bevestigd',
        vrij boolean NOT NULL DEFAULT false,
        antwoord text NOT NULL DEFAULT 'eigen',
        organisator text NOT NULL DEFAULT '',
        online boolean NOT NULL DEFAULT false,
        link text NOT NULL DEFAULT '',
        geschat boolean NOT NULL DEFAULT false,
        bijgewerkt timestamptz NOT NULL DEFAULT now(),
        UNIQUE (koppeling_id, agenda_id, extern_id))""",
    "CREATE INDEX IF NOT EXISTS agenda_items_start ON agenda_items (start)",
    # Begin van de omschrijving, voor verbergregels (bijvoorbeeld de naam van een Whaller-sphere).
    "ALTER TABLE agenda_items ADD COLUMN IF NOT EXISTS omschrijving text NOT NULL DEFAULT ''",
    # Eigen kleur van een afspraak (Google: colorId), zoals in Google Agenda.
    "ALTER TABLE agenda_items ADD COLUMN IF NOT EXISTS kleur text NOT NULL DEFAULT ''",
    # Reistijd: gevonden adressen (ook 'niet gevonden', zodat de dienst niet steeds dezelfde vraag krijgt) en routes.
    """CREATE TABLE IF NOT EXISTS plekken (
        sleutel text PRIMARY KEY,
        tekst text NOT NULL,
        lon double precision,
        lat double precision,
        label text NOT NULL DEFAULT '',
        gevonden boolean NOT NULL DEFAULT false,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Gekozen vervoer per afspraak (bij een terugkerende afspraak voor de hele reeks): fiets, auto, ov, lopen of geen.
    """CREATE TABLE IF NOT EXISTS agenda_vervoer (
        sleutel text PRIMARY KEY,
        vervoer text NOT NULL CHECK (vervoer IN ('fiets', 'auto', 'ov', 'lopen', 'geen')),
        titel text NOT NULL DEFAULT '',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS routes (
        sleutel text PRIMARY KEY,
        duur int NOT NULL,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Kortlevende 'state' voor het koppelen bij Google en Microsoft (tegen nagemaakte terugkeerverzoeken).
    """CREATE TABLE IF NOT EXISTS oauth_staat (
        staat text PRIMARY KEY,
        soort text NOT NULL,
        opties jsonb NOT NULL DEFAULT '{}',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Voorstellen van Clara (een blok in de agenda zetten): pas na een klik van Martijn komt het in de agenda.
    """CREATE TABLE IF NOT EXISTS agenda_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE SET NULL,
        titel text NOT NULL,
        start timestamptz NOT NULL,
        eind timestamptz NOT NULL,
        domein text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'open',
        koppeling_id int,
        extern_id text,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Voorstel van Clara voor een bepaalde agenda (bijvoorbeeld die van Sanne).
    "ALTER TABLE agenda_voorstellen ADD COLUMN IF NOT EXISTS agenda text NOT NULL DEFAULT ''",
    # Reistijd per afspraak (of per reeks, via de iCalUID): een eigen adres als de afspraak er geen (goed) heeft, en of
    # Clara de reistijd elke keer zelf inplant (Martijn zette dat aan met een klik).
    """CREATE TABLE IF NOT EXISTS agenda_reisinfo (
        sleutel text PRIMARY KEY,
        adres text NOT NULL DEFAULT '',
        auto boolean NOT NULL DEFAULT false,
        titel text NOT NULL DEFAULT '',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Herhalende afspraken: bij welke reeks hoort een afspraak (Google recurringEventId, Outlook seriesMasterId).
    "ALTER TABLE agenda_items ADD COLUMN IF NOT EXISTS reeks text NOT NULL DEFAULT ''",
    # Reeksen die Clara (na een klik) maakte, zodat ze die later kan stoppen, een keer overslaan of verwijderen.
    """CREATE TABLE IF NOT EXISTS agenda_reeksen (
        id serial PRIMARY KEY,
        koppeling_id int NOT NULL REFERENCES agenda_koppelingen(id) ON DELETE CASCADE,
        agenda_id text NOT NULL,
        extern_id text NOT NULL,
        titel text NOT NULL,
        start timestamptz NOT NULL,
        eind timestamptz NOT NULL,
        herhaal jsonb NOT NULL,
        voor text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'actief',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Een reeks van Clara kan ook de reistijd bij een reeks van iemand anders zijn (soort 'reistijd', met de bron erbij).
    "ALTER TABLE agenda_reeksen ADD COLUMN IF NOT EXISTS soort text NOT NULL DEFAULT 'eigen'",
    "ALTER TABLE agenda_reeksen ADD COLUMN IF NOT EXISTS bron_koppeling int",
    "ALTER TABLE agenda_reeksen ADD COLUMN IF NOT EXISTS bron_reeks text NOT NULL DEFAULT ''",
    # Voorstellen: een nieuwe afspraak (eventueel herhalend, eventueel ter vervanging van een reeks), of een reeks
    # stoppen, een keer overslaan of verwijderen.
    "ALTER TABLE agenda_voorstellen ADD COLUMN IF NOT EXISTS soort text NOT NULL DEFAULT 'nieuw'",
    "ALTER TABLE agenda_voorstellen ADD COLUMN IF NOT EXISTS herhaal jsonb",
    "ALTER TABLE agenda_voorstellen ADD COLUMN IF NOT EXISTS reeks_id int",
    "ALTER TABLE agenda_voorstellen ADD COLUMN IF NOT EXISTS datum date",
    # Vergaderingen uit de raadsagenda (Notubiz, of een agendalink zoals Bundeling) die Martijn in zijn agenda overnam.
    """CREATE TABLE IF NOT EXISTS agenda_overgenomen (
        id serial PRIMARY KEY,
        bron_koppeling int NOT NULL,
        bron_extern text NOT NULL,
        doel_koppeling int NOT NULL REFERENCES agenda_koppelingen(id) ON DELETE CASCADE,
        doel_agenda text NOT NULL,
        extern_id text NOT NULL,
        titel text NOT NULL,
        start timestamptz NOT NULL,
        eind timestamptz NOT NULL,
        locatie text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'actief',
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        UNIQUE (bron_koppeling, bron_extern, doel_koppeling))""",
    # Beschikbaarheid delen: mag Clara in dit account blokken 'Bezet' zetten, en welke blokken staan er al.
    "ALTER TABLE agenda_koppelingen ADD COLUMN IF NOT EXISTS spiegel boolean NOT NULL DEFAULT true",
    # Wat er in de blokken in dit account komt: '' (de algemene keuze), 'bezet', 'titel' (privé) of 'details' (titel en plek,
    # zichtbaar voor wie de agenda met details mag zien, zoals een partner in de privé-agenda).
    "ALTER TABLE agenda_koppelingen ADD COLUMN IF NOT EXISTS spiegel_detail text NOT NULL DEFAULT ''",
    """CREATE TABLE IF NOT EXISTS agenda_spiegel (
        doel_koppeling int NOT NULL REFERENCES agenda_koppelingen(id) ON DELETE CASCADE,
        bron text NOT NULL,
        doel_agenda text NOT NULL,
        extern_id text NOT NULL,
        titel text NOT NULL DEFAULT '',
        start timestamptz NOT NULL,
        eind timestamptz NOT NULL,
        voorlopig boolean NOT NULL DEFAULT false,
        bijgewerkt timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (doel_koppeling, bron))""",
    "ALTER TABLE agenda_spiegel ADD COLUMN IF NOT EXISTS locatie text NOT NULL DEFAULT ''",
    "ALTER TABLE agenda_spiegel ADD COLUMN IF NOT EXISTS zichtbaar boolean NOT NULL DEFAULT false",
    # Bram (postkamer): eigen koppelingen met toestemming voor mail, los van die van Clara.
    # claude: mag Bram de tekst van mails uit dit account naar Claude sturen om ze te sorteren.
    """CREATE TABLE IF NOT EXISTS post_koppelingen (
        id serial PRIMARY KEY,
        soort text NOT NULL CHECK (soort IN ('google', 'microsoft')),
        naam text NOT NULL,
        account text NOT NULL DEFAULT '',
        tenant text NOT NULL DEFAULT '',
        domein text NOT NULL DEFAULT 'prive',
        geheim text,
        claude boolean NOT NULL DEFAULT false,
        actief boolean NOT NULL DEFAULT true,
        laatst timestamptz,
        fout text,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Berichten in de inbox, zonder de tekst zelf (die gaat hooguit één keer naar Claude). status: open (in de inbox)
    # of weg (gearchiveerd, hier of in Gmail/Outlook zelf). Het oordeel van Bram: categorie, prioriteit, één regel
    # (wat het is en wat het vraagt), een voorstel in woorden en de bijbehorende knop (actie).
    """CREATE TABLE IF NOT EXISTS post_berichten (
        id serial PRIMARY KEY,
        koppeling_id int NOT NULL REFERENCES post_koppelingen(id) ON DELETE CASCADE,
        extern_id text NOT NULL,
        draad text NOT NULL DEFAULT '',
        van_naam text NOT NULL DEFAULT '',
        van_adres text NOT NULL DEFAULT '',
        aan text NOT NULL DEFAULT '',
        onderwerp text NOT NULL DEFAULT '',
        fragment text NOT NULL DEFAULT '',
        ontvangen timestamptz NOT NULL,
        gelezen boolean NOT NULL DEFAULT false,
        labels jsonb NOT NULL DEFAULT '[]',
        link text NOT NULL DEFAULT '',
        nieuwsbrief boolean NOT NULL DEFAULT false,
        bron_categorie text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'open',
        categorie text NOT NULL DEFAULT '',
        prioriteit text NOT NULL DEFAULT '',
        regel text NOT NULL DEFAULT '',
        voorstel text NOT NULL DEFAULT '',
        actie text NOT NULL DEFAULT '',
        beoordeeld_door text NOT NULL DEFAULT '',
        beoordeeld timestamptz,
        gezien timestamptz NOT NULL DEFAULT now(),
        UNIQUE (koppeling_id, extern_id))""",
    "CREATE INDEX IF NOT EXISTS post_berichten_open ON post_berichten (status, ontvangen DESC)",
    # Een gesprek met Bram over één bericht, en wat Bram daarbij voorstelt: een antwoord versturen, een afspraak of
    # een herinnering in de agenda. Uitgevoerd wordt het pas na een klik van Martijn.
    "ALTER TABLE post_berichten ADD COLUMN IF NOT EXISTS gesprek_id int REFERENCES gesprekken(id) ON DELETE SET NULL",
    # Uitschrijven: wanneer Bram het deed, of de link als het alleen via de website van de afzender kan.
    # Gesprek met Bram over de hele postkamer (kader 'postkamer'), los van de gesprekken over één bericht. Daarin kan Bram
    # ook voorstellen om meer berichten tegelijk op te ruimen (soort 'bulk').
    "ALTER TABLE gesprekken ADD COLUMN IF NOT EXISTS kader text NOT NULL DEFAULT ''",
    "ALTER TABLE post_berichten ADD COLUMN IF NOT EXISTS uitgeschreven timestamptz",
    "ALTER TABLE post_berichten ADD COLUMN IF NOT EXISTS uitschrijf_link text NOT NULL DEFAULT ''",
    # Zelf verplaatst (actie, lezen of weg) gaat voor het oordeel van Bram. Een afzenderregel doet dat voortaan
    # vanzelf voor elke nieuwe mail van dat adres.
    "ALTER TABLE post_berichten ADD COLUMN IF NOT EXISTS groep_handmatig text NOT NULL DEFAULT ''",
    # Mappen in Gmail en Outlook waarin Martijn archiveert: de laatst gebruikte komen als snelknop boven de lijst.
    """CREATE TABLE IF NOT EXISTS post_mapgebruik (
        koppeling_id int NOT NULL REFERENCES post_koppelingen(id) ON DELETE CASCADE,
        map_id text NOT NULL,
        naam text NOT NULL,
        aantal int NOT NULL DEFAULT 0,
        laatst timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (koppeling_id, map_id))""",
    """CREATE TABLE IF NOT EXISTS post_afzenderregels (
        van_adres text PRIMARY KEY,
        groep text NOT NULL CHECK (groep IN ('actie', 'lezen', 'weg')),
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS post_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE CASCADE,
        bericht_id int REFERENCES post_berichten(id) ON DELETE CASCADE,
        soort text NOT NULL CHECK (soort IN ('antwoord', 'afspraak', 'herinnering')),
        gegevens jsonb NOT NULL DEFAULT '{}',
        status text NOT NULL DEFAULT 'open',
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # (na het aanmaken, zodat het ook op een lege database werkt) soort 'bulk' erbij
    "ALTER TABLE post_voorstellen DROP CONSTRAINT IF EXISTS post_voorstellen_soort_check",
    "ALTER TABLE post_voorstellen ADD CONSTRAINT post_voorstellen_soort_check CHECK (soort IN ('antwoord', 'afspraak', 'herinnering', 'bulk'))",
    # Regels voor binnenkomende mail (zie bram/regels.py): als een nieuwe mail aan de voorwaarden voldoet, doet Bram
    # meteen wat de regel zegt (gelezen, label, naar een map of archiveren). Volgorde telt: de eerste regel die past.
    """CREATE TABLE IF NOT EXISTS post_regels (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        actief boolean NOT NULL DEFAULT true,
        volgorde int NOT NULL DEFAULT 0,
        koppeling_id int REFERENCES post_koppelingen(id) ON DELETE CASCADE,
        voorwaarden jsonb NOT NULL DEFAULT '{}',
        acties jsonb NOT NULL DEFAULT '{}',
        aantal int NOT NULL DEFAULT 0,
        laatst timestamptz,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS post_regel_log (
        id serial PRIMARY KEY,
        regel_id int REFERENCES post_regels(id) ON DELETE CASCADE,
        koppeling_id int REFERENCES post_koppelingen(id) ON DELETE CASCADE,
        van text NOT NULL DEFAULT '',
        onderwerp text NOT NULL DEFAULT '',
        wat text NOT NULL DEFAULT '',
        fout text NOT NULL DEFAULT '',
        tijd timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS post_regel_log_tijd ON post_regel_log (tijd DESC)",
    # De namen van de bijlagen (NULL: niet bekend), voor regels als 'met een factuur in de bijlage'.
    "ALTER TABLE post_berichten ADD COLUMN IF NOT EXISTS bijlagen jsonb",
    # Regels met bijlagen: opslaan in Google Drive (drive: dit Google-account gaf daar toestemming voor) en het logboek
    # per bericht (niet twee keer doorsturen) met een link naar de map in Drive.
    "ALTER TABLE post_koppelingen ADD COLUMN IF NOT EXISTS drive boolean NOT NULL DEFAULT false",
    "ALTER TABLE post_regel_log ADD COLUMN IF NOT EXISTS bericht_id int",
    "ALTER TABLE post_regel_log ADD COLUMN IF NOT EXISTS link text NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS post_regel_log_bericht ON post_regel_log (regel_id, bericht_id)",
    # ---------- Taken: kanbanbord ----------
    # Een taak met eventueel een start- en einddatum; dan staat hij ook als afspraak in de agenda (agenda_*: welke).
    """CREATE TABLE IF NOT EXISTS takenbord (
        id serial PRIMARY KEY,
        titel text NOT NULL,
        beschrijving text NOT NULL DEFAULT '',
        prio text NOT NULL DEFAULT 'middel' CHECK (prio IN ('laag', 'middel', 'hoog')),
        status text NOT NULL DEFAULT 'nieuw' CHECK (status IN ('nieuw', 'triage', 'gepland', 'actief', 'wachtend', 'afgerond')),
        wacht_op text NOT NULL DEFAULT '',
        startdatum date,
        starttijd time,
        einddatum date,
        eindtijd time,
        doel text NOT NULL DEFAULT '',
        agenda_koppeling int,
        agenda_id text NOT NULL DEFAULT '',
        agenda_extern text NOT NULL DEFAULT '',
        agenda_spec text NOT NULL DEFAULT '',
        agenda_fout text NOT NULL DEFAULT '',
        bericht_id int REFERENCES post_berichten(id) ON DELETE SET NULL,
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now(),
        afgerond timestamptz)""",
    # Noor: voorstellen uit het gesprek over het takenbord (een nieuwe taak, of een taak wijzigen). Pas na Martijns klik.
    """CREATE TABLE IF NOT EXISTS taak_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE CASCADE,
        soort text NOT NULL CHECK (soort IN ('nieuw', 'wijzig')),
        taak_id int REFERENCES takenbord(id) ON DELETE CASCADE,
        gegevens jsonb NOT NULL DEFAULT '{}',
        status text NOT NULL DEFAULT 'open',
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # ---------- Vera: nieuwsredactie ----------
    # Eigen bronnen voor 'overig nieuws' (keepers- en politiek nieuws leest Vera uit de werkruimtes).
    """CREATE TABLE IF NOT EXISTS vera_bronnen (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        url text NOT NULL,
        soort text NOT NULL DEFAULT 'feed' CHECK (soort IN ('feed', 'google')),
        rubriek text NOT NULL DEFAULT 'Algemeen',
        actief boolean NOT NULL DEFAULT true,
        laatst timestamptz,
        status text NOT NULL DEFAULT '',
        fout text NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS vera_berichten (
        id serial PRIMARY KEY,
        bron_id int REFERENCES vera_bronnen(id) ON DELETE SET NULL,
        guid text NOT NULL UNIQUE,
        titel text NOT NULL,
        url text NOT NULL,
        samenvatting text NOT NULL DEFAULT '',
        bron text NOT NULL DEFAULT '',
        rubriek text NOT NULL DEFAULT '',
        gepubliceerd timestamptz,
        binnen timestamptz NOT NULL DEFAULT now(),
        score int,
        waarom text NOT NULL DEFAULT '',
        ook_bij text NOT NULL DEFAULT '',
        verborgen boolean NOT NULL DEFAULT false)""",
    "CREATE INDEX IF NOT EXISTS vera_berichten_binnen ON vera_berichten (binnen DESC)",
    """CREATE TABLE IF NOT EXISTS vera_gelezen (
        soort text NOT NULL,
        bericht int NOT NULL,
        tijd timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (soort, bericht))""",
    # Voorstellen uit het gesprek met Vera over haar bronnen (pas na Martijns klik).
    """CREATE TABLE IF NOT EXISTS vera_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE CASCADE,
        soort text NOT NULL CHECK (soort IN ('nieuw', 'wijzig', 'aan', 'uit', 'weg')),
        bron_id int REFERENCES vera_bronnen(id) ON DELETE CASCADE,
        gegevens jsonb NOT NULL DEFAULT '{}',
        status text NOT NULL DEFAULT 'open',
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # De standaardbronnen één keer klaarzetten (daarna beheer je ze zelf op Nieuws › Bronnen).
    _vera_bronnen(),
    # Landelijk politiek nieuws: een tweede stroom in Vera's eigen bronnen (naast 'overig').
    "ALTER TABLE vera_bronnen ADD COLUMN IF NOT EXISTS stroom text NOT NULL DEFAULT 'overig'",
    "ALTER TABLE vera_berichten ADD COLUMN IF NOT EXISTS stroom text NOT NULL DEFAULT 'overig'",
    "ALTER TABLE vera_bronnen DROP CONSTRAINT IF EXISTS vera_bronnen_stroom_check",
    "ALTER TABLE vera_bronnen ADD CONSTRAINT vera_bronnen_stroom_check CHECK (stroom IN ('overig', 'landelijk'))",
    _vera_bronnen("landelijk"),
    # ---------- Jesse: socials ----------
    # Postvoorstellen uit het gesprek met Jesse: tekst om te kopiëren. Jesse post nooit zelf.
    """CREATE TABLE IF NOT EXISTS jesse_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE SET NULL,
        kanaal text NOT NULL,
        voor text NOT NULL DEFAULT '',
        tekst text NOT NULL,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'bewaard', 'weg')),
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Jesse luistert mee op de socials: eigen bronnen (Reddit, Mastodon, Bluesky, YouTube, RSS), de berichten en wat gelezen is.
    """CREATE TABLE IF NOT EXISTS jesse_bronnen (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        soort text NOT NULL CHECK (soort IN ('reddit', 'mastodon', 'bluesky', 'youtube', 'rss')),
        adres text NOT NULL,
        stroom text NOT NULL DEFAULT 'keepers' CHECK (stroom IN ('keepers', 'politiek', 'overig')),
        actief boolean NOT NULL DEFAULT true,
        laatst timestamptz,
        status text NOT NULL DEFAULT '',
        fout text NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS jesse_berichten (
        id serial PRIMARY KEY,
        bron_id int REFERENCES jesse_bronnen(id) ON DELETE SET NULL,
        platform text NOT NULL,
        stroom text NOT NULL,
        guid text NOT NULL UNIQUE,
        auteur text NOT NULL DEFAULT '',
        tekst text NOT NULL,
        url text NOT NULL,
        tijd timestamptz,
        binnen timestamptz NOT NULL DEFAULT now(),
        interacties int,
        score int,
        toon text NOT NULL DEFAULT '',
        waarom text NOT NULL DEFAULT '',
        verborgen boolean NOT NULL DEFAULT false)""",
    "CREATE INDEX IF NOT EXISTS jesse_berichten_binnen ON jesse_berichten (binnen DESC)",
    """CREATE TABLE IF NOT EXISTS jesse_gelezen (
        bericht int PRIMARY KEY,
        tijd timestamptz NOT NULL DEFAULT now())""",
    _jesse_bronnen(),
    # Herhalende taken: een reeks waar losse taken (met elk een afspraak) van gemaakt worden. gemaakt_tot onthoudt tot welke
    # dag de taken al gemaakt zijn, zodat een taak die Martijn weghaalt niet terugkomt.
    """CREATE TABLE IF NOT EXISTS takenreeksen (
        id serial PRIMARY KEY,
        titel text NOT NULL,
        beschrijving text NOT NULL DEFAULT '',
        prio text NOT NULL DEFAULT 'middel',
        status text NOT NULL DEFAULT 'gepland',
        soort text NOT NULL DEFAULT 'week' CHECK (soort IN ('week', 'maand')),
        dagen jsonb NOT NULL DEFAULT '[]',
        interval int NOT NULL DEFAULT 1,
        begindatum date NOT NULL,
        einddatum date,
        starttijd time,
        eindtijd time,
        doel text NOT NULL DEFAULT '',
        gemaakt_tot date,
        actief boolean NOT NULL DEFAULT true,
        klaar boolean NOT NULL DEFAULT false,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS reeks_id int REFERENCES takenreeksen(id) ON DELETE SET NULL",
    # Takenarchief: afgeronde taken die van het bord af zijn (zelf gearchiveerd, of automatisch na een maand).
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS gearchiveerd timestamptz",
    "CREATE INDEX IF NOT EXISTS takenbord_archief ON takenbord (gearchiveerd DESC) WHERE gearchiveerd IS NOT NULL",
    # ---------- CRM: relaties, kansen en projecten (zie crm/) ----------
    # Activiteiten: waar een kans of project bij hoort. soort 'commercieel' (fases met waarde in euro's) of 'initiatief'
    # (politiek: geen geld, eigen fases). code sluit aan bij de domeinen van de mailboxen (zerohero, upperspire, fbim).
    """CREATE TABLE IF NOT EXISTS crm_activiteiten (
        code text PRIMARY KEY,
        naam text NOT NULL,
        soort text NOT NULL DEFAULT 'commercieel' CHECK (soort IN ('commercieel', 'initiatief')),
        volgorde int NOT NULL DEFAULT 0,
        actief boolean NOT NULL DEFAULT true)""",
    """INSERT INTO crm_activiteiten (code, naam, soort, volgorde) VALUES ('zerohero', 'ZEROHERO', 'commercieel', 1),
        ('upperspire', 'Upper Spire', 'commercieel', 2), ('fbim', 'IV-professional', 'commercieel', 3), ('politiek', 'Politiek', 'initiatief', 4)
        ON CONFLICT (code) DO NOTHING""",
    """CREATE TABLE IF NOT EXISTS crm_organisaties (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        domein text NOT NULL DEFAULT '',
        website text NOT NULL DEFAULT '',
        notitie text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS crm_organisaties_domein ON crm_organisaties (lower(domein)) WHERE domein <> ''",
    # Contactpersonen. Uit de mail opgebouwd (bron 'mail'): per afzender één contact; verborgen = niet tonen
    # (bijvoorbeeld een automatische afzender die toch doorkwam).
    """CREATE TABLE IF NOT EXISTS crm_contacten (
        id serial PRIMARY KEY,
        naam text NOT NULL DEFAULT '',
        email text NOT NULL DEFAULT '',
        organisatie_id int REFERENCES crm_organisaties(id) ON DELETE SET NULL,
        functie text NOT NULL DEFAULT '',
        telefoon text NOT NULL DEFAULT '',
        notitie text NOT NULL DEFAULT '',
        activiteit text NOT NULL DEFAULT '',
        bron text NOT NULL DEFAULT 'handmatig',
        mails int NOT NULL DEFAULT 0,
        laatste_mail timestamptz,
        verborgen boolean NOT NULL DEFAULT false,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS crm_contacten_email ON crm_contacten (lower(email)) WHERE email <> ''",
    """CREATE TABLE IF NOT EXISTS crm_projecten (
        id serial PRIMARY KEY,
        titel text NOT NULL,
        activiteit text NOT NULL REFERENCES crm_activiteiten(code),
        status text NOT NULL DEFAULT 'gepland' CHECK (status IN ('idee', 'gepland', 'actief', 'afgerond', 'gestopt')),
        omschrijving text NOT NULL DEFAULT '',
        datum date,
        start date,
        eind date,
        organisatie_id int REFERENCES crm_organisaties(id) ON DELETE SET NULL,
        contact_id int REFERENCES crm_contacten(id) ON DELETE SET NULL,
        budget_kosten numeric(12,2),
        budget_opbrengst numeric(12,2),
        kosten numeric(12,2),
        opbrengst numeric(12,2),
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS crm_kansen (
        id serial PRIMARY KEY,
        titel text NOT NULL,
        activiteit text NOT NULL REFERENCES crm_activiteiten(code),
        fase text NOT NULL,
        omschrijving text NOT NULL DEFAULT '',
        organisatie_id int REFERENCES crm_organisaties(id) ON DELETE SET NULL,
        contact_id int REFERENCES crm_contacten(id) ON DELETE SET NULL,
        waarde numeric(12,2),
        kans int CHECK (kans BETWEEN 0 AND 100),
        verwacht date,
        volgende_stap text NOT NULL DEFAULT '',
        volgende_datum date,
        taak_id int REFERENCES takenbord(id) ON DELETE SET NULL,
        project_id int REFERENCES crm_projecten(id) ON DELETE SET NULL,
        gesloten timestamptz,
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    "ALTER TABLE crm_projecten ADD COLUMN IF NOT EXISTS kans_id int REFERENCES crm_kansen(id) ON DELETE SET NULL",
    # De tijdlijn van een kans of project: notities, gekoppelde mails, nieuws- en socialberichten, links en fasewissels.
    """CREATE TABLE IF NOT EXISTS crm_tijdlijn (
        id serial PRIMARY KEY,
        kans_id int REFERENCES crm_kansen(id) ON DELETE CASCADE,
        project_id int REFERENCES crm_projecten(id) ON DELETE CASCADE,
        soort text NOT NULL CHECK (soort IN ('notitie', 'mail', 'nieuws', 'social', 'link', 'fase')),
        titel text NOT NULL DEFAULT '',
        tekst text NOT NULL DEFAULT '',
        url text NOT NULL DEFAULT '',
        bericht_id int REFERENCES post_berichten(id) ON DELETE SET NULL,
        tijd timestamptz NOT NULL DEFAULT now(),
        CHECK (kans_id IS NOT NULL OR project_id IS NOT NULL))""",
    "CREATE INDEX IF NOT EXISTS crm_tijdlijn_kans ON crm_tijdlijn (kans_id, tijd DESC)",
    "CREATE INDEX IF NOT EXISTS crm_tijdlijn_project ON crm_tijdlijn (project_id, tijd DESC)",
    # Sjablonen voor terugkerende projecten (zoals een uitgave van het keeperscongres): vaste taken met het aantal dagen
    # voor (negatief) of na de projectdatum.
    """CREATE TABLE IF NOT EXISTS crm_sjablonen (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        activiteit text REFERENCES crm_activiteiten(code) ON DELETE SET NULL,
        taken jsonb NOT NULL DEFAULT '[]',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS project_id int REFERENCES crm_projecten(id) ON DELETE SET NULL",
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS kans_id int REFERENCES crm_kansen(id) ON DELETE SET NULL",
    # Eigen volgorde binnen een kolom (slepen op het bord). Leeg: automatisch op prioriteit en datum.
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS volgorde int",
    # Taken uit een regel in Post: links naar de bijlagen (in Google Drive) en een betaallink (knop Betalen).
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS bijlagen jsonb NOT NULL DEFAULT '[]'",
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS betaallink text NOT NULL DEFAULT ''",
    # Voorstellen van Iris in het gesprek ("maak een kans van die mail van Jan"): pas na Martijns klik aangemaakt.
    """CREATE TABLE IF NOT EXISTS crm_voorstellen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE CASCADE,
        bericht_id int REFERENCES gesprek_berichten(id) ON DELETE CASCADE,
        gegevens jsonb NOT NULL DEFAULT '{}',
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'gemaakt', 'weg')),
        kans_id int REFERENCES crm_kansen(id) ON DELETE SET NULL,
        project_id int REFERENCES crm_projecten(id) ON DELETE SET NULL,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Dagelijkse overzichten per mail (Promonitor, ZEROHERO): zelf in te stellen onderdelen, opmaak, tijd en ontvangers.
    # onderdelen: [{"code", "aan", "titel", "max", "opties": {...}}] in de volgorde van de mail.
    """CREATE TABLE IF NOT EXISTS overzichten (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        werkruimte text NOT NULL CHECK (werkruimte IN ('politiek', 'zerohero')),
        actief boolean NOT NULL DEFAULT false,
        tijd time NOT NULL DEFAULT '08:00',
        dagen int[] NOT NULL DEFAULT '{0,1,2,3,4,5,6}',
        onderwerp text NOT NULL DEFAULT '',
        kop text NOT NULL DEFAULT '',
        intro text NOT NULL DEFAULT '',
        afsluiting text NOT NULL DEFAULT '',
        kleur text NOT NULL DEFAULT '#FF0000',
        afzender text NOT NULL DEFAULT '',
        antwoord_naar text NOT NULL DEFAULT '',
        telegram boolean NOT NULL DEFAULT false,
        leeg_versturen boolean NOT NULL DEFAULT true,
        onderdelen jsonb NOT NULL DEFAULT '[]',
        laatst timestamptz,
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # rol eigen: Martijn zelf (alles, met links naar Buurmanitor). rol lid: een fractielid of ander (geen links naar
    # Buurmanitor, geen persoonlijke onderdelen zoals agenda en taken). persoon: de Whaller-naam in Promonitor, voor de
    # eigen deadlines en agendapunten van die persoon.
    """CREATE TABLE IF NOT EXISTS overzicht_ontvangers (
        id serial PRIMARY KEY,
        overzicht_id int NOT NULL REFERENCES overzichten(id) ON DELETE CASCADE,
        naam text NOT NULL DEFAULT '',
        email text NOT NULL,
        rol text NOT NULL DEFAULT 'lid' CHECK (rol IN ('eigen', 'lid')),
        persoon text NOT NULL DEFAULT '',
        actief boolean NOT NULL DEFAULT true,
        laatst timestamptz,
        fout text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS overzicht_ontvangers_uniek ON overzicht_ontvangers (overzicht_id, lower(email))",
    """CREATE TABLE IF NOT EXISTS overzicht_verzonden (
        id bigserial PRIMARY KEY,
        overzicht_id int NOT NULL REFERENCES overzichten(id) ON DELETE CASCADE,
        tijd timestamptz NOT NULL DEFAULT now(),
        aan text NOT NULL,
        gelukt boolean NOT NULL,
        tekst text NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS overzicht_verzonden_tijd ON overzicht_verzonden (overzicht_id, tijd DESC)",
    # Iris' adviezen (ochtend, avond, of wat je zelf instelt), de feedback erop en de lessen die Iris daaruit trekt.
    # bronnen: lijst met codes (post, agenda, taken, crm, politiek, zerohero, nieuws, socials, meldingen).
    """CREATE TABLE IF NOT EXISTS iris_adviessoorten (
        id serial PRIMARY KEY,
        naam text NOT NULL,
        actief boolean NOT NULL DEFAULT true,
        tijd time NOT NULL DEFAULT '07:00',
        dagen int[] NOT NULL DEFAULT '{0,1,2,3,4,5,6}',
        opdracht text NOT NULL DEFAULT '',
        bronnen jsonb NOT NULL DEFAULT '[]',
        horizon int NOT NULL DEFAULT 7,
        lengte text NOT NULL DEFAULT 'kort',
        mail boolean NOT NULL DEFAULT false,
        mail_aan text NOT NULL DEFAULT '',
        telegram boolean NOT NULL DEFAULT false,
        laatst timestamptz,
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS iris_adviezen (
        id serial PRIMARY KEY,
        soort_id int REFERENCES iris_adviessoorten(id) ON DELETE SET NULL,
        naam text NOT NULL,
        tijd timestamptz NOT NULL DEFAULT now(),
        samenvatting text NOT NULL DEFAULT '',
        punten jsonb NOT NULL DEFAULT '[]',
        context_tekens int NOT NULL DEFAULT 0,
        oordeel smallint,
        opmerking text NOT NULL DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS iris_adviezen_tijd ON iris_adviezen (tijd DESC)",
    # Taken die Iris in een advies voorstelt: [{titel, toelichting, prio, deadline, link, status open|gemaakt|weg, taak_id}]
    "ALTER TABLE iris_adviezen ADD COLUMN IF NOT EXISTS taken jsonb NOT NULL DEFAULT '[]'",
    """CREATE TABLE IF NOT EXISTS iris_feedback (
        id serial PRIMARY KEY,
        advies_id int NOT NULL REFERENCES iris_adviezen(id) ON DELETE CASCADE,
        punt int,
        oordeel smallint NOT NULL DEFAULT 0,
        opmerking text NOT NULL DEFAULT '',
        verwerkt boolean NOT NULL DEFAULT false,
        tijd timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS iris_lessen (
        id serial PRIMARY KEY,
        tekst text NOT NULL,
        actief boolean NOT NULL DEFAULT true,
        bron text NOT NULL DEFAULT 'zelf',
        feedback_id int REFERENCES iris_feedback(id) ON DELETE SET NULL,
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Signal (alleen lezen, als gekoppeld apparaat). Van elke chat: naam en hoeveel berichten er langskwamen; de tekst
    # alleen bij meelezen. Voorstellen voor taken en afspraken alleen bij chats met voorstellen aan.
    """CREATE TABLE IF NOT EXISTS signal_chats (
        id serial PRIMARY KEY,
        sleutel text NOT NULL UNIQUE,
        soort text NOT NULL DEFAULT 'persoon',
        naam text NOT NULL DEFAULT '',
        eigen_naam text NOT NULL DEFAULT '',
        domein text NOT NULL DEFAULT 'prive',
        meelezen boolean NOT NULL DEFAULT false,
        voorstellen boolean NOT NULL DEFAULT true,
        aantal int NOT NULL DEFAULT 0,
        laatst timestamptz,
        geanalyseerd_tot bigint NOT NULL DEFAULT 0,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS signal_berichten (
        id bigserial PRIMARY KEY,
        chat_id int NOT NULL REFERENCES signal_chats(id) ON DELETE CASCADE,
        ts bigint NOT NULL,
        van text NOT NULL DEFAULT '',
        van_mij boolean NOT NULL DEFAULT false,
        tekst text NOT NULL DEFAULT '',
        tijd timestamptz NOT NULL,
        UNIQUE (chat_id, ts, van))""",
    "CREATE INDEX IF NOT EXISTS signal_berichten_chat ON signal_berichten (chat_id, id)",
    # Archief: berichten bewaren op de server zonder dat Bram of Iris (Claude) ze lezen.
    "ALTER TABLE signal_chats ADD COLUMN IF NOT EXISTS archief boolean NOT NULL DEFAULT false",
    # Waar de taak buiten Buurmanitor staat: afspraak (agenda), google_taak (Google Taken) of google_weg (in Google verwijderd)
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS agenda_soort text NOT NULL DEFAULT 'afspraak'",
    # Waar een chat vandaan komt: signal, whatsapp (export ingelezen) of teams (Microsoft Teams)
    "ALTER TABLE signal_chats ADD COLUMN IF NOT EXISTS bron text NOT NULL DEFAULT 'signal'",
    # Wanneer een bericht in Buurmanitor kwam (bij een ingelezen export later dan het bericht zelf)
    "ALTER TABLE signal_berichten ADD COLUMN IF NOT EXISTS binnen timestamptz NOT NULL DEFAULT now()",
    # Verwijderd van het scherm: niets meer bewaren en niet meer tonen, ook als er nieuwe berichten komen (terug te zetten).
    "ALTER TABLE signal_chats ADD COLUMN IF NOT EXISTS verborgen boolean NOT NULL DEFAULT false",
    "CREATE INDEX IF NOT EXISTS signal_berichten_zoek ON signal_berichten USING gin (to_tsvector('dutch', tekst))",
    """CREATE TABLE IF NOT EXISTS signal_voorstellen (
        id serial PRIMARY KEY,
        chat_id int NOT NULL REFERENCES signal_chats(id) ON DELETE CASCADE,
        soort text NOT NULL,
        titel text NOT NULL,
        datum date,
        begintijd time,
        eindtijd time,
        locatie text NOT NULL DEFAULT '',
        toelichting text NOT NULL DEFAULT '',
        bericht_id bigint,
        status text NOT NULL DEFAULT 'open',
        uitslag text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # De tekst van een meegestuurd bestand (bijvoorbeeld bij Noor: taken uit een document). Gaat mee naar Claude,
    # maar staat niet in het gesprek op het scherm; daar staat alleen de bestandsnaam.
    "ALTER TABLE gesprek_berichten ADD COLUMN IF NOT EXISTS bijlage text",
    # Standup: elke werkdag een gesprek met Iris over de dag. Eén per dag, met de samenvatting (de afspraken) na afloop.
    """CREATE TABLE IF NOT EXISTS standups (
        id serial PRIMARY KEY,
        datum date NOT NULL UNIQUE,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE SET NULL,
        samenvatting text NOT NULL DEFAULT '',
        afgerond timestamptz,
        gemeld timestamptz,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Wanneer Clara een agenda voor het laatst met succes ophaalde ('laatst' is de laatste poging, ook als die mislukte).
    "ALTER TABLE agenda_koppelingen ADD COLUMN IF NOT EXISTS gelukt timestamptz",
    "UPDATE agenda_koppelingen SET gelukt = laatst WHERE gelukt IS NULL AND fout IS NULL AND laatst IS NOT NULL",
    # Feedback uit de standup die Iris wil onthouden: pas een les (iris_lessen) na Martijns klik.
    """CREATE TABLE IF NOT EXISTS standup_lessen (
        id serial PRIMARY KEY,
        gesprek_id int REFERENCES gesprekken(id) ON DELETE CASCADE,
        tekst text NOT NULL,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'onthouden', 'weg')),
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    # Doorlopende herhalende taak: altijd precies één open taak (de eerstvolgende keer); afgevinkt komt de volgende,
    # een gemiste keer blijft als één taak te laat staan. Zulke taken komen niet in de agenda (zonder_agenda).
    "ALTER TABLE takenreeksen ADD COLUMN IF NOT EXISTS doorlopend boolean NOT NULL DEFAULT false",
    "ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS zonder_agenda boolean NOT NULL DEFAULT false",
    # Koppeling met Administratie (app/exact/taken.py). adm_klaar: waardoor Buurmanitor de taak afrondde (daarna laat hij hem met rust);
    # adm_info: de uitleg daarbij; adm_hint: een vraag aan Martijn; adm_nee: bewijs dat hij afwees; adm_stuk: de factuur in Administratie
    """ALTER TABLE takenbord ADD COLUMN IF NOT EXISTS adm_klaar text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS adm_info text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS adm_hint text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS adm_hint_sleutel text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS adm_nee jsonb NOT NULL DEFAULT '[]',
        ADD COLUMN IF NOT EXISTS adm_stuk int""",
    # Bijlagen die Martijn zelf bij een taak opslaat (zie taken/bijlagen.py); ze gaan met de taak mee als die verdwijnt.
    """CREATE TABLE IF NOT EXISTS taak_bestanden (
        id serial PRIMARY KEY,
        taak_id integer NOT NULL REFERENCES takenbord(id) ON DELETE CASCADE,
        naam text NOT NULL,
        type text NOT NULL,
        grootte integer NOT NULL,
        inhoud bytea NOT NULL,
        aangemaakt timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS taak_bestanden_taak ON taak_bestanden (taak_id)",
    # CRM: een contactpersoon kan bij meerdere organisaties horen en een organisatie heeft meerdere contactpersonen.
    # crm_contacten.organisatie_id blijft de hoofdorganisatie (voor kansen, projecten en de mail); een trigger zorgt dat
    # die altijd ook in de koppeltabel staat.
    """CREATE TABLE IF NOT EXISTS crm_contact_organisaties (
        contact_id int NOT NULL REFERENCES crm_contacten(id) ON DELETE CASCADE,
        organisatie_id int NOT NULL REFERENCES crm_organisaties(id) ON DELETE CASCADE,
        functie text NOT NULL DEFAULT '',
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (contact_id, organisatie_id))""",
    "CREATE INDEX IF NOT EXISTS crm_contact_organisaties_org ON crm_contact_organisaties (organisatie_id)",
    """INSERT INTO crm_contact_organisaties (contact_id, organisatie_id, functie)
       SELECT id, organisatie_id, functie FROM crm_contacten WHERE organisatie_id IS NOT NULL ON CONFLICT DO NOTHING""",
    """CREATE OR REPLACE FUNCTION crm_hoofdorganisatie_koppelen() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN
         IF NEW.organisatie_id IS NOT NULL THEN
           INSERT INTO crm_contact_organisaties (contact_id, organisatie_id) VALUES (NEW.id, NEW.organisatie_id) ON CONFLICT DO NOTHING;
         END IF;
         RETURN NEW;
       END $$""",
    "DROP TRIGGER IF EXISTS crm_hoofdorganisatie ON crm_contacten",
    """CREATE TRIGGER crm_hoofdorganisatie AFTER INSERT OR UPDATE OF organisatie_id ON crm_contacten
       FOR EACH ROW EXECUTE FUNCTION crm_hoofdorganisatie_koppelen()""",
    # Verrijken: profielen (LinkedIn, Instagram, website ...) en wat Buurmanitor online vond als voorstel, tot Martijn het overneemt.
    "ALTER TABLE crm_contacten ADD COLUMN IF NOT EXISTS profielen jsonb NOT NULL DEFAULT '{}'",
    "ALTER TABLE crm_contacten ADD COLUMN IF NOT EXISTS verrijkt timestamptz",
    "ALTER TABLE crm_contacten ADD COLUMN IF NOT EXISTS verrijk_fout text NOT NULL DEFAULT ''",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS profielen jsonb NOT NULL DEFAULT '{}'",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS omschrijving text NOT NULL DEFAULT ''",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS plaats text NOT NULL DEFAULT ''",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS sector text NOT NULL DEFAULT ''",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS verrijkt timestamptz",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS verrijk_fout text NOT NULL DEFAULT ''",
    """CREATE TABLE IF NOT EXISTS crm_verrijkingen (
        id serial PRIMARY KEY,
        contact_id int REFERENCES crm_contacten(id) ON DELETE CASCADE,
        organisatie_id int REFERENCES crm_organisaties(id) ON DELETE CASCADE,
        veld text NOT NULL,
        waarde text NOT NULL,
        bron text NOT NULL DEFAULT '',
        toelichting text NOT NULL DEFAULT '',
        zekerheid text NOT NULL DEFAULT 'middel' CHECK (zekerheid IN ('hoog', 'middel')),
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'overgenomen', 'afgewezen')),
        aangemaakt timestamptz NOT NULL DEFAULT now(),
        CHECK ((contact_id IS NULL) <> (organisatie_id IS NULL)))""",
    "CREATE INDEX IF NOT EXISTS crm_verrijkingen_contact ON crm_verrijkingen (contact_id) WHERE contact_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS crm_verrijkingen_org ON crm_verrijkingen (organisatie_id) WHERE organisatie_id IS NOT NULL",
    # Samenvoegen: de mailadressen en domeinen van een weggevoegd dubbel record blijven bij het record dat je houdt,
    # zodat nieuwe mail van dat adres bij de goede relatie komt (in kleine letters).
    "ALTER TABLE crm_contacten ADD COLUMN IF NOT EXISTS andere_emails text[] NOT NULL DEFAULT '{}'",
    "ALTER TABLE crm_organisaties ADD COLUMN IF NOT EXISTS andere_domeinen text[] NOT NULL DEFAULT '{}'",
    "CREATE INDEX IF NOT EXISTS crm_contacten_andere_emails ON crm_contacten USING gin (andere_emails)",
    "CREATE INDEX IF NOT EXISTS crm_organisaties_andere_domeinen ON crm_organisaties USING gin (andere_domeinen)",
    # Administratie (fase 1, alleen lezen): de koppeling met Exact Online. Eén rij; tokens versleuteld met de kluis.
    """CREATE TABLE IF NOT EXISTS exact_koppeling (
        id int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        geheim text NOT NULL,
        toegang text,
        toegang_tot timestamptz,
        divisie int,
        divisie_naam text NOT NULL DEFAULT '',
        gebruiker text NOT NULL DEFAULT '',
        gekoppeld timestamptz NOT NULL DEFAULT now(),
        opgehaald timestamptz,
        fout text)""",
    # Stamgegevens uit Exact: rekeningschema, btw-codes, dagboeken, relaties, btw-aangiften (zoals Exact ze geeft).
    """CREATE TABLE IF NOT EXISTS exact_stam (
        soort text NOT NULL,
        sleutel text NOT NULL,
        gegevens jsonb NOT NULL,
        bijgewerkt timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (soort, sleutel))""",
    # Alle boekingsregels uit Exact (sync op Timestamp), ook de bankregels van SNS en Mollie.
    """CREATE TABLE IF NOT EXISTS exact_regels (
        id uuid PRIMARY KEY,
        entry_id uuid,
        stand bigint NOT NULL DEFAULT 0,
        datum date NOT NULL,
        jaar int,
        periode int,
        dagboek text NOT NULL DEFAULT '',
        boekstuk int,
        regel int NOT NULL DEFAULT 0,
        soort int,
        rekening text NOT NULL DEFAULT '',
        rekening_naam text NOT NULL DEFAULT '',
        relatie_code text NOT NULL DEFAULT '',
        relatie_naam text NOT NULL DEFAULT '',
        omschrijving text NOT NULL DEFAULT '',
        bedrag numeric(14,2),
        btw_grondslag numeric(14,2),
        btw_bedrag numeric(14,2),
        btw_code text NOT NULL DEFAULT '',
        btw_perc numeric(7,4),
        factuurnummer int,
        uw_ref text NOT NULL DEFAULT '',
        betaalkenmerk text NOT NULL DEFAULT '',
        document uuid,
        status int,
        valuta text NOT NULL DEFAULT '',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS exact_regels_jaar ON exact_regels (jaar, periode)",
    "CREATE INDEX IF NOT EXISTS exact_regels_entry ON exact_regels (entry_id)",
    "CREATE INDEX IF NOT EXISTS exact_regels_dagboek ON exact_regels (dagboek, datum)",
    "CREATE INDEX IF NOT EXISTS exact_regels_relatie ON exact_regels (relatie_code)",
    """CREATE TABLE IF NOT EXISTS exact_sync (
        bron text PRIMARY KEY,
        stand bigint NOT NULL DEFAULT 0,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Eigen keuze van de rubriek per btw-code (gaat voor wat Buurmanitor afleidt).
    """CREATE TABLE IF NOT EXISTS exact_btw_rubriek (
        btw_code text PRIMARY KEY,
        rubriek text NOT NULL)""",
    # Mollie rechtstreeks: betalingen, uitbetalingen, facturen en saldomutaties (alleen lezen).
    """CREATE TABLE IF NOT EXISTS mollie_items (
        soort text NOT NULL CHECK (soort IN ('betaling', 'uitbetaling', 'factuur', 'mutatie')),
        id text NOT NULL,
        moment timestamptz,
        bedrag numeric(14,2),
        omschrijving text NOT NULL DEFAULT '',
        koppel text NOT NULL DEFAULT '',
        gegevens jsonb NOT NULL DEFAULT '{}',
        bijgewerkt timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (soort, id))""",
    "CREATE INDEX IF NOT EXISTS mollie_items_moment ON mollie_items (soort, moment)",
    "CREATE INDEX IF NOT EXISTS mollie_items_koppel ON mollie_items (koppel) WHERE koppel <> ''",
    # Uitbetalingen van Stripe (kaartverkoop via Ticket Tailor) met per uitbetaling de betalingen en kosten die erin zitten.
    # regels: [{id, soort, moment, bruto, kosten, netto, naam, omschrijving, verwijzing}]; geen e-mailadressen of kaartgegevens.
    """CREATE TABLE IF NOT EXISTS stripe_uitbetaling (
        id text PRIMARY KEY,
        aankomst date NOT NULL,
        bedrag numeric(14,2) NOT NULL,
        valuta text NOT NULL DEFAULT 'EUR',
        status text NOT NULL DEFAULT '',
        regels jsonb NOT NULL DEFAULT '[]',
        compleet boolean NOT NULL DEFAULT false,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # De verkoopboeking die Buurmanitor na akkoord bij een uitbetaling maakte: '' (nog niet), bezig, geboekt, controle of fout.
    "ALTER TABLE stripe_uitbetaling ADD COLUMN IF NOT EXISTS boek_status text NOT NULL DEFAULT ''",
    "ALTER TABLE stripe_uitbetaling ADD COLUMN IF NOT EXISTS boek_info jsonb NOT NULL DEFAULT '{}'",
    "ALTER TABLE stripe_uitbetaling ADD COLUMN IF NOT EXISTS boek_moment timestamptz",
    # Petra's btw-overzicht (uit haar Excel), om Buurmanitors berekening mee te vergelijken.
    """CREATE TABLE IF NOT EXISTS btw_petra (
        jaar int NOT NULL,
        maand int NOT NULL,
        sleutel text NOT NULL,
        bedrag numeric(14,2),
        PRIMARY KEY (jaar, maand, sleutel))""",
    # Exact zet codes rechts uitgelijnd met spaties ervoor ("  2"): zonder spaties bewaren, zodat ze op elkaar passen.
    """UPDATE exact_regels SET rekening = btrim(rekening), dagboek = btrim(dagboek), btw_code = btrim(btw_code),
         relatie_code = btrim(relatie_code)
       WHERE rekening <> btrim(rekening) OR dagboek <> btrim(dagboek) OR btw_code <> btrim(btw_code)
          OR relatie_code <> btrim(relatie_code)""",
    "DELETE FROM exact_stam WHERE sleutel <> btrim(sleutel)",
    "UPDATE exact_btw_rubriek SET btw_code = btrim(btw_code) WHERE btw_code <> btrim(btw_code)",
    # Administratie fase 2 en 3: aangeleverde stukken (facturen en bonnetjes), het voorstel, de vragen en de boeking.
    """CREATE TABLE IF NOT EXISTS adm_stukken (
        id serial PRIMARY KEY,
        bron text NOT NULL CHECK (bron IN ('upload', 'mail', 'telegram', 'postbus')),
        ref text NOT NULL DEFAULT '',
        hash text NOT NULL,
        naam text NOT NULL DEFAULT '',
        mime text NOT NULL DEFAULT '',
        data bytea,
        notitie text NOT NULL DEFAULT '',
        ontvangen timestamptz NOT NULL DEFAULT now(),
        status text NOT NULL DEFAULT 'nieuw',
        gelezen jsonb,
        voorstel jsonb,
        vragen jsonb NOT NULL DEFAULT '[]',
        waarschuwingen jsonb NOT NULL DEFAULT '[]',
        fout text NOT NULL DEFAULT '',
        exact_document uuid,
        exact_entry uuid,
        exact_boekstuk int,
        telegram_bericht bigint,
        geboekt timestamptz,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS adm_stukken_hash ON adm_stukken (hash)",
    "CREATE INDEX IF NOT EXISTS adm_stukken_status ON adm_stukken (status, ontvangen)",
    "CREATE INDEX IF NOT EXISTS adm_stukken_ref ON adm_stukken (ref) WHERE ref <> ''",
    # Wat Martijn per relatie heeft gekozen: gaat voor hoe Petra boekte. Met automatisch: boeken zonder klik.
    """CREATE TABLE IF NOT EXISTS adm_regels (
        relatie uuid PRIMARY KEY,
        naam text NOT NULL DEFAULT '',
        soort text NOT NULL DEFAULT 'inkoop',
        rekening text NOT NULL DEFAULT '',
        codes jsonb NOT NULL DEFAULT '{}',
        automatisch boolean NOT NULL DEFAULT false,
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Facturen met posten op verschillende rekeningen (leaseprijs en brandstof): {"brandstofvoorschot": "44000", ...}.
    "ALTER TABLE adm_regels ADD COLUMN IF NOT EXISTS posten jsonb NOT NULL DEFAULT '{}'",
    # Logboek: alles wat Buurmanitor met een stuk deed, en alles wat hij in Exact schreef.
    """CREATE TABLE IF NOT EXISTS adm_log (
        id bigserial PRIMARY KEY,
        moment timestamptz NOT NULL DEFAULT now(),
        stuk_id int,
        wat text NOT NULL,
        door text NOT NULL DEFAULT 'buurmanitor',
        gegevens jsonb NOT NULL DEFAULT '{}')""",
    "CREATE INDEX IF NOT EXISTS adm_log_stuk ON adm_log (stuk_id, moment)",
    # Voorstellen voor toewijzingsregels in Exact (vaste bankposten zonder factuur), afgeleid uit eerdere bankboekingen.
    """CREATE TABLE IF NOT EXISTS adm_toewijzing (
        id serial PRIMARY KEY,
        sleutel text NOT NULL UNIQUE,
        woorden text NOT NULL,
        rekening text NOT NULL,
        btw_code text NOT NULL DEFAULT '',
        aantal int NOT NULL DEFAULT 0,
        vast int NOT NULL DEFAULT 0,
        open int NOT NULL DEFAULT 0,
        voorbeelden jsonb NOT NULL DEFAULT '[]',
        status text NOT NULL DEFAULT 'voorstel',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # Waarom een betaling geen factuur nodig heeft (vaste reden, zie betalingen.REDENEN).
    "ALTER TABLE adm_bank ADD COLUMN IF NOT EXISTS reden text NOT NULL DEFAULT ''",
    # Of de factuur in Exact die Martijn bij een betaling koos (status 'factuur'): de openstaande post uit Exact.
    "ALTER TABLE adm_bank ADD COLUMN IF NOT EXISTS factuur jsonb",
    # Wat Martijn met een openstaande verkoopfactuur deed: gekoppeld aan een betaling (Mollie of bank) of afgeschreven
    # als oninbaar (met de creditnota die Buurmanitor boekte). Afletteren in Exact gebeurt daarna nog apart.
    """CREATE TABLE IF NOT EXISTS adm_debiteur (
        hid text PRIMARY KEY,
        status text NOT NULL CHECK (status IN ('betaald', 'oninbaar')),
        bron text NOT NULL DEFAULT '',
        ref text NOT NULL DEFAULT '',
        info jsonb NOT NULL DEFAULT '{}',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
    # 'Geen match': deze betaling hoort zeker niet bij deze verkoopfactuur. klant en betaler zijn alleen gevuld als de
    # betaler een andere naam heeft dan de klant: dan geldt het voor alle facturen van die klant (het leren).
    """CREATE TABLE IF NOT EXISTS adm_debiteur_nee (
        hid text NOT NULL,
        bron text NOT NULL,
        ref text NOT NULL,
        klant text NOT NULL DEFAULT '',
        betaler text NOT NULL DEFAULT '',
        moment timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (hid, bron, ref))""",
    # 'Is niet dubbel': deze bankbetaling (die direct op kosten staat) en deze geboekte factuur zijn twee verschillende dingen.
    """CREATE TABLE IF NOT EXISTS adm_niet_dubbel (
        regel text NOT NULL,
        boekstuk text NOT NULL,
        moment timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (regel, boekstuk))""",
    # Over welke maanden de btw-aangifte al is ingediend (door Martijn aangevinkt, of gezien aan een teruggaaf).
    """CREATE TABLE IF NOT EXISTS adm_btw_ingediend (
        jaar int NOT NULL,
        maand int NOT NULL,
        bron text NOT NULL DEFAULT 'handmatig',
        moment timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (jaar, maand))""",
    # Wat er precies bij de Belastingdienst is ingevuld: {rubriek: {omzet, btw}} in hele euro's, 5b als voorbelasting.
    """CREATE TABLE IF NOT EXISTS adm_aangifte (
        jaar int NOT NULL,
        maand int NOT NULL,
        cijfers jsonb NOT NULL,
        moment timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (jaar, maand))""",
    # De kopie van de verzonden aangifte (pdf van Mijn Belastingdienst Zakelijk) en het aangiftenummer dat erop staat.
    "ALTER TABLE adm_aangifte ADD COLUMN IF NOT EXISTS kenmerk text NOT NULL DEFAULT ''",
    "ALTER TABLE adm_aangifte ADD COLUMN IF NOT EXISTS bestandsnaam text NOT NULL DEFAULT ''",
    "ALTER TABLE adm_aangifte ADD COLUMN IF NOT EXISTS pdf bytea",
    # Achteraf voor het archief ingelezen: alleen om terug te zien, telt niet mee bij de correcties op eerdere maanden.
    "ALTER TABLE adm_aangifte ADD COLUMN IF NOT EXISTS archief boolean NOT NULL DEFAULT false",
    # Bedragen die bovenop de boekingen van de maand in een aangifte gaan: een correctie op een eerdere maand (van_jaar en
    # van_maand gevuld) of een eigen regel (bijvoorbeeld privégebruik auto in december).
    """CREATE TABLE IF NOT EXISTS adm_aangifte_extra (
        id bigserial PRIMARY KEY,
        jaar int NOT NULL,
        maand int NOT NULL,
        rubriek text NOT NULL,
        omzet numeric(14,2) NOT NULL DEFAULT 0,
        btw numeric(14,2) NOT NULL DEFAULT 0,
        omschrijving text NOT NULL DEFAULT '',
        van_jaar int,
        van_maand int,
        moment timestamptz NOT NULL DEFAULT now())""",
    # Auto's van de zaak, voor de btw over privégebruik in de laatste aangifte van het jaar (vak 1d). Per jaar staat in adm_auto_jaar
    # hoe er gerekend wordt; extra regels met auto_id komen daaruit.
    """CREATE TABLE IF NOT EXISTS adm_auto (
        id serial PRIMARY KEY,
        kenteken text NOT NULL UNIQUE,
        naam text NOT NULL DEFAULT '',
        bestuurder text NOT NULL DEFAULT '',
        waarde numeric(14,2),
        soort text NOT NULL DEFAULT 'lease',
        btw_aanschaf numeric(14,2) NOT NULL DEFAULT 0,
        van date,
        tot date,
        moment timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS adm_auto_jaar (
        auto_id int NOT NULL REFERENCES adm_auto(id) ON DELETE CASCADE,
        jaar int NOT NULL,
        manier text NOT NULL DEFAULT 'forfait',
        km_totaal int,
        km_prive int,
        btw_kosten numeric(14,2),
        bijdrage numeric(14,2) NOT NULL DEFAULT 0,
        PRIMARY KEY (auto_id, jaar))""",
    "ALTER TABLE adm_aangifte_extra ADD COLUMN IF NOT EXISTS auto_id int REFERENCES adm_auto(id) ON DELETE CASCADE",
    # Nettolonen uit de loonstroken van Loket.nl. De pdf zelf wordt niet bewaard; het rekeningnummer staat versleuteld (kluis).
    """CREATE TABLE IF NOT EXISTS adm_loon_persoon (
        nummer int PRIMARY KEY,
        naam text NOT NULL,
        kort text NOT NULL,
        rekening_naam text NOT NULL DEFAULT '',
        iban text NOT NULL DEFAULT '',
        moment timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS adm_loon (
        id serial PRIMARY KEY,
        nummer int NOT NULL REFERENCES adm_loon_persoon(nummer) ON DELETE CASCADE,
        jaar int NOT NULL,
        maand int NOT NULL,
        soort text NOT NULL DEFAULT '',
        netto numeric(14,2) NOT NULL,
        verrekend numeric(14,2) NOT NULL DEFAULT 0,
        overgemaakt timestamptz,
        moment timestamptz NOT NULL DEFAULT now(),
        UNIQUE (nummer, jaar, maand, soort, netto))""",
    # Zakelijke aankopen die Martijn privé betaalde (creditcard). Eén declaratie is één inkoopboeking op zijn eigen relatie, met
    # alle bonnen erbij; hij maakt dan één bedrag over. status: bezig, geboekt, controle of fout.
    """CREATE TABLE IF NOT EXISTS adm_declaratie (
        id serial PRIMARY KEY,
        nummer text NOT NULL UNIQUE,
        jaar int NOT NULL,
        maand int NOT NULL,
        status text NOT NULL DEFAULT 'bezig',
        totaal numeric(14,2) NOT NULL DEFAULT 0,
        voorstel jsonb NOT NULL DEFAULT '{}',
        document uuid,
        bijlagen jsonb NOT NULL DEFAULT '[]',
        entry uuid,
        boekstuk int,
        fout text NOT NULL DEFAULT '',
        moment timestamptz NOT NULL DEFAULT now())""",
    # Martijn gaf aan dat hij deze factuur heeft overgemaakt (via het betaalscherm), zodat hij niet twee keer betaalt
    "ALTER TABLE adm_stukken ADD COLUMN IF NOT EXISTS overgemaakt timestamptz",
    "ALTER TABLE adm_stukken ADD COLUMN IF NOT EXISTS prive_betaald boolean NOT NULL DEFAULT false",
    "ALTER TABLE adm_stukken ADD COLUMN IF NOT EXISTS declaratie_id int REFERENCES adm_declaratie(id) ON DELETE SET NULL",
    # Martijn gaf aan dat hij deze declaratie naar zichzelf heeft overgemaakt
    "ALTER TABLE adm_declaratie ADD COLUMN IF NOT EXISTS overgemaakt timestamptz",
    # Een stapel bonnen in één keer geüpload: één bericht in Telegram voor de hele stapel in plaats van een per bon. klaar: alles is binnen.
    """CREATE TABLE IF NOT EXISTS adm_bundel (
        id text PRIMARY KEY,
        klaar boolean NOT NULL DEFAULT false,
        gemeld timestamptz,
        moment timestamptz NOT NULL DEFAULT now())""",
    "ALTER TABLE adm_stukken ADD COLUMN IF NOT EXISTS bundel text REFERENCES adm_bundel(id) ON DELETE SET NULL",
    # Verkoopfacturen maken: een offerte (of opdracht in woorden) met de facturen die eruit volgen. status van een factuur: voorstel, bezig,
    # controle, fout of gemaakt. voor_ids: de open facturen van deze klant in Exact vlak voor het aanmaken (om hem terug te vinden als de verbinding wegvalt).
    """CREATE TABLE IF NOT EXISTS adm_offerte (
        id serial PRIMARY KEY,
        bron text NOT NULL DEFAULT 'upload',
        naam text NOT NULL DEFAULT '',
        mime text NOT NULL DEFAULT '',
        data bytea,
        sha256 text UNIQUE,
        tekst text NOT NULL DEFAULT '',
        gelezen jsonb,
        waarschuwingen jsonb NOT NULL DEFAULT '[]',
        status text NOT NULL DEFAULT 'nieuw',
        fout text NOT NULL DEFAULT '',
        moment timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS adm_verkoop (
        id serial PRIMARY KEY,
        offerte_id int REFERENCES adm_offerte(id) ON DELETE SET NULL,
        relatie text NOT NULL DEFAULT '',
        klant jsonb NOT NULL DEFAULT '{}',
        regels jsonb NOT NULL DEFAULT '[]',
        titel text NOT NULL DEFAULT '',
        wanneer text NOT NULL DEFAULT '',
        datum date,
        referentie text NOT NULL DEFAULT '',
        opmerking text NOT NULL DEFAULT '',
        mail_van text NOT NULL DEFAULT '',
        mail_aan text NOT NULL DEFAULT '',
        mail_tekst text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'voorstel',
        totaal numeric(14,2),
        voor_ids jsonb,
        exact_id uuid,
        nummer int,
        document uuid,
        pdf bytea,
        concept text NOT NULL DEFAULT '',
        fout text NOT NULL DEFAULT '',
        herinnerd date,
        gemaakt timestamptz,
        moment timestamptz NOT NULL DEFAULT now())""",
    # Het factuursjabloon in Exact: 'standaard', 'zerohero', of leeg: Buurmanitor bepaalt het aan de hand van de inhoud
    "ALTER TABLE adm_verkoop ADD COLUMN IF NOT EXISTS sjabloon text NOT NULL DEFAULT ''",
    # De datum op de factuur, gekozen bij het akkoord ('datum' is wanneer Martijn wil factureren)
    "ALTER TABLE adm_verkoop ADD COLUMN IF NOT EXISTS factuurdatum date",
    # Wanneer de factuurmail echt verstuurd is. verzonden_hoe: 'mailbox' (gevonden bij Verzonden) of 'hand' (Martijn gaf het door)
    """ALTER TABLE adm_verkoop ADD COLUMN IF NOT EXISTS verzonden timestamptz,
        ADD COLUMN IF NOT EXISTS verzonden_hoe text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS verzonden_van text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS verzonden_aan text NOT NULL DEFAULT '',
        ADD COLUMN IF NOT EXISTS mail_link text NOT NULL DEFAULT ''""",
    # Eerdere verkoopfacturen uit Exact met hun regels: voor de prijzen per klant en om te zien waar Martijn zijn opmerking zet
    """CREATE TABLE IF NOT EXISTS exact_facturen (
        id uuid PRIMARY KEY,
        gegevens jsonb NOT NULL,
        regels jsonb NOT NULL DEFAULT '[]',
        moment timestamptz NOT NULL DEFAULT now())""",
    # Herinneringen aan klanten: wanneer Buurmanitor een conceptmail met de factuur klaarzette (versturen doet Martijn zelf)
    """CREATE TABLE IF NOT EXISTS adm_herinnering (
        id serial PRIMARY KEY,
        hid text NOT NULL,
        nummer text NOT NULL DEFAULT '',
        klant text NOT NULL DEFAULT '',
        mail_van text NOT NULL DEFAULT '',
        mail_aan text NOT NULL DEFAULT '',
        concept text NOT NULL DEFAULT '',
        moment timestamptz NOT NULL DEFAULT now())""",
    # Stukken kunnen ook uit Google Drive komen (bron 'drive'): de controle op bron gebeurt in de code.
    "ALTER TABLE adm_stukken DROP CONSTRAINT IF EXISTS adm_stukken_bron_check",
    # Facturen in Google Drive: wat Buurmanitor erin las, om ze aan betalingen zonder factuur te koppelen.
    """CREATE TABLE IF NOT EXISTS adm_drive (
        id text PRIMARY KEY,
        naam text NOT NULL,
        mime text NOT NULL DEFAULT '',
        map text NOT NULL DEFAULT '',
        grootte int,
        gewijzigd timestamptz,
        datum date,
        kop text NOT NULL DEFAULT '',
        bedragen jsonb NOT NULL DEFAULT '[]',
        totaal numeric(14,2),
        stuk_id int,
        fout text NOT NULL DEFAULT '',
        gezien timestamptz NOT NULL DEFAULT now())""",
    # Bankregels zonder factuur die Martijn heeft afgedaan ("geen factuur nodig": bankkosten, belasting, eigen rekening).
    """CREATE TABLE IF NOT EXISTS adm_bank (
        regel uuid PRIMARY KEY,
        status text NOT NULL DEFAULT 'geen_factuur',
        notitie text NOT NULL DEFAULT '',
        bijgewerkt timestamptz NOT NULL DEFAULT now())""",
] +tekst.sql_migraties("vera_berichten", ["titel", "samenvatting", "waarom"])
