# Buurmanitor

De persoonlijke portal van Martijn Buurman: één login en één overzicht voor politiek, privé, ZEROHERO, FB/IM en
Upper Spire, met een team van zes persona's (Iris, Clara, Bram, Noor, Vera en Jesse). Het ontwerp staat in het
project Personal Assistant (ontwerp versie 0.6).

## Stand: fase 4 (Bram, postkamer: eerste deel)

- Inloggen via Caddy en Authelia (wachtwoord plus TOTP), met het proxygeheim en een exacte herkomstcontrole.
- Vandaag: meldingen, de werkruimtes Politiek en ZEROHERO, het team en de server.
- Politiek: Promonitor één op één onder `/politiek` (map `app/politiek`), in de huisstijl van de portal.
- ZEROHERO: de Doellijn één op één onder `/zerohero` (map `app/zerohero`), in de huisstijl van de portal. De
  achtergrondtaken (Google, MailerLite, YouTube, Meta, Threads, Ticket Tailor, WooCommerce, Claude-rekening en het
  weekplan van de adviseur) starten nu bij het opstarten, niet pas bij het eerste bezoek aan het dashboard.
- Iris, de coördinator, om mee te praten. Ze ziet in fase 0 alleen wat de portal zelf weet.
- Meldingen op drie niveaus, als banner en als systeemmelding op je scherm; urgent ook via Telegram (optioneel).
- Eén planner voor alle automatische taken, met een slot in PostgreSQL tegen dubbel draaien.
- Gezondheid: geheugen, schijf, back-ups, verbruik van Claude en de taken.

Huisstijl: Barlow en Barlow Condensed (zelf gehost, OFL), blauw #2563B8 met donkerblauw #14427E voor tekst.
Het logo (twee buurhuizen) is eigen werk.

- Clara (Agenda): al je agenda's in één week, met dubbele boekingen, krappe overgangen, open uitnodigingen en vrije
  blokken. Uitnodigingen beantwoorden en blokken inplannen kan, maar alleen na jouw klik. Praat met Clara over je agenda;
  stelt ze een tijdstip voor, dan verschijnt dat als knop.

- Bram (Post): de inbox van Gmail en Outlook in één lijst zoals in Gmail, met links de mappen Actie nodig, Lezen en
  Kan weg en de mailboxen, en per bericht één regel en een voorstel. Vink berichten aan en de knoppen verschijnen. Per account kies je of Claude de inhoud mag lezen; anders sorteert Bram op regels.
  Archiveren, labelen, gelezen markeren, verwijderen (naar de prullenbak) en uitschrijven bij nieuwsbrieven (met één
  klik volgens RFC 8058, anders met een mail naar het uitschrijfadres) alleen na jouw klik. Per bericht kun je Bram iets vragen: hij leest de mail
  en de bijlagen (pdf, agenda-uitnodiging, tekst) en zet een antwoord, een afspraak (ook in de agenda van Sanne) of een
  herinnering klaar. Versturen of inplannen gebeurt pas na jouw klik; een antwoord kun je eerst aanpassen. Met
  "Vraag Bram" in Post spar je over de hele postkamer (aangevinkte berichten leest hij helemaal); hij kan dan ook
  voorstellen om meer berichten tegelijk op te ruimen.

Volgende fases: Bram verder (Teams, WhatsApp en Signal), Noor (5), Vera (6) en Jesse (7).

## Opbouw

- `app/kern`: instellingen, database, toegang, planner, meldingen, Claude-client, gezondheid.
- `app/kern/prefix.py`: draait een werkruimte-app onder een voorvoegsel (/politiek) zonder de code ervan te
  veranderen; links, formulieren en doorverwijzingen krijgen het voorvoegsel erbij.
- `app/bram`: bronnen (Gmail en Outlook), ophalen en sorteren (planner-taak `post`, elke 5 minuten) en schermen.
- `app/clara`: bronnen (Google, Microsoft 365, ICS, raadsagenda uit Notubiz), synchroniseren (planner-taak `agenda`,
  elke 5 minuten), analyse (pure functies), gesprek en schermen. Tokens en geheime agendalinks staan versleuteld in de
  database met `KLUIS_SLEUTEL` uit `.env`.
- `app/zerohero`: de Doellijn, met de database `doellijn` (die al in de PostgreSQL van de cockpit stond). Alle
  instellingen staan met `ZEROHERO_` ervoor in `~/buurmanitor/zerohero.env`. n8n roept `/intern/...` aan op
  `cockpit-app`; na de overstap draagt de portal die naam ook en geeft `/intern/...` door aan de werkruimte.
- `app/politiek`: Promonitor, met een eigen database (`promonitor`, ook in de PostgreSQL van de cockpit) en eigen
  instellingen met `POLITIEK_` ervoor (eigen Claude-sleutel, Telegram en mail).
- `app/personas/*.yaml`: de beschrijving van elke persona. Aanpassen en `bijwerken.sh` draaien is genoeg.
- `app/schema.py`: tabellen van de portal; migraties draaien bij elke start.
- `deploy/`: installeren, bijwerken, back-up en sleutels.
- De database `buurmanitor` draait in de bestaande PostgreSQL 17 van de cockpit; er is geen extra databasecontainer.

## Installeren op de server (eenmalig)

1. Een alleen-lezen deploy-sleutel voor deze repository maken:

   ```
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/buurmanitor_deploy -C buurmanitor-server
   printf '\nHost github-buurmanitor\n  HostName github.com\n  User git\n  IdentityFile ~/.ssh/buurmanitor_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config
   cat ~/.ssh/buurmanitor_deploy.pub
   ```

   Zet de getoonde regel op GitHub bij deze repository onder Settings, Deploy keys (zonder schrijfrechten).

2. De code ophalen en installeren:

   ```
   mkdir -p ~/buurmanitor
   git clone github-buurmanitor:Neighbour-nu/buurmanitor.git ~/buurmanitor/app
   bash ~/buurmanitor/app/deploy/installeer.sh
   bash ~/buurmanitor/app/deploy/sleutel.sh
   ```

   `installeer.sh` controleert de DNS, maakt de database, start de app, voegt de portal toe aan Authelia en Caddy
   (met controle en terugzetten bij een fout) en zet de nachtelijke back-up klaar (03:37).
   `sleutel.sh` vraagt verborgen om de Claude-sleutel (werkruimte Assistent) en optioneel Telegram.

## Beheer

| Wat | Hoe |
|---|---|
| Nieuwe versie | `bash ~/buurmanitor/app/deploy/bijwerken.sh` |
| Sleutels wijzigen | `bash ~/buurmanitor/app/deploy/sleutel.sh` |
| Clara: kluis en apps | `bash ~/buurmanitor/app/deploy/clara.sh` |
| Sleutels ZEROHERO | `bash ~/buurmanitor/app/deploy/zerohero-sleutel.sh claude` (of admin, google, mailerlite, meta, threads, tickettailor, youtube, wordpress) |
| Logboek | `cd ~/buurmanitor && docker compose logs --tail=100 app` |
| Back-up | elke nacht 03:37 in `~/buurmanitor/backups`, de laatste 60 |
| Back-up Politiek | elke nacht 03:27 in `~/promonitor/backups` (na de overstap uit de cockpit-database) |
| Back-up ZEROHERO | elke nacht 03:17 in `~/cockpit/backups`, ongewijzigd |

## Clara: reistijd

Clara rekent de reistijd naar afspraken buiten de deur uit. Vervoer: tot 6 km hemelsbreed de fiets, midden in een grote
stad het openbaar vervoer, anders de auto. Per afspraak (bij een reeks voor alle keren) kies je in de week ander
vervoer, of zeg je het tegen Clara. Reistijdblokken komen alleen na een klik in je agenda en dragen een kenmerk in de
omschrijving, zodat Clara ze herkent.

Routedienst: **Google Maps** als `GOOGLE_MAPS_KEY` is ingesteld (Routes API en Geocoding API; OV volgens de
dienstregeling voor het tijdstip van de afspraak, auto zonder files), anders **OpenRouteService** (api.heigit.org; het
oude adres api.openrouteservice.org stopt in november 2026). OpenRouteService kent geen OV: dan is de OV-tijd een
schatting (autotijd x 1,5 plus 20 minuten). Die schatting geldt ook als Google op dat tijdstip geen OV vindt.
Adressen en routes (ook 'niet gevonden' en 'geen route') worden bewaard, zodat je ruim binnen het gratis maandvolume
van Google blijft (op dit moment 10.000 routes en 10.000 adressen per maand).

Google Maps instellen (console.cloud.google.com, hetzelfde project als de agenda-app mag):

1. Facturering: koppel een betaalaccount aan het project (vereist door Google, ook binnen het gratis volume).
   Zet desgewenst bij Budgetten en meldingen een budget van een paar euro met een melding.
2. API's en services › Bibliotheek: zet **Routes API** en **Geocoding API** aan.
3. API's en services › Inloggegevens › API-sleutel maken. Beperk de sleutel: API-beperkingen op Routes API en
   Geocoding API; toepassingsbeperking op IP-adressen: het IPv4- en IPv6-adres van de server.
4. `bash ~/buurmanitor/app/deploy/clara.sh` en plak de sleutel bij Google Maps.

Vertrekpunt: op Agenda › Koppelingen › Reistijd. Het adres staat alleen in de database, niet in de code.

## Clara: apps bij Google en Microsoft

Clara koppelt met je eigen app bij Google en bij Microsoft. Die maak je één keer aan; daarna zet je de gegevens met
`bash ~/buurmanitor/app/deploy/clara.sh` op de server (de geheimen zie je niet terwijl je ze plakt).

**Google** (console.cloud.google.com, ingelogd met je Workspace-account van neighbour.nu):

1. Maak een project, bijvoorbeeld `Buurmanitor`, en zet bij API's en services de **Google Calendar API** aan.
2. Google Auth Platform › Branding: app-naam `Buurmanitor`, je eigen e-mailadres.
3. Audience: staan neighbour.nu en zerohero.one in **dezelfde** Workspace, kies **Internal**. Zijn het twee aparte
   Workspaces, kies **External** en zet de status op **In production** (niet Testing: dan vervalt de toegang na 7 dagen).
   Je ziet bij het koppelen dan een waarschuwing dat de app niet geverifieerd is; die kun je voor je eigen app negeren.
4. Data access: voeg de scopes `.../auth/calendar.readonly` en `.../auth/calendar.events` toe.
5. Clients › Create client › Web application. Authorized redirect URI:
   `https://buurmanitor.neighbour.nu/clara/koppel/google/terug`. Kopieer client-id en client-geheim.

**Microsoft** (entra.microsoft.com, ingelogd in een organisatie waar je beheerder bent, bijvoorbeeld IV-professional):

1. App-registraties › Nieuwe registratie. Naam `Buurmanitor`. Ondersteunde accounttypen: **Accounts in een
   organisatiemap (multitenant)**. Omleidings-URI (Web): `https://buurmanitor.neighbour.nu/clara/koppel/microsoft/terug`.
2. Verificatie: voeg nog een omleidings-URI toe: `https://buurmanitor.neighbour.nu/clara/koppel/microsoft/beheerder`.
3. Certificaten en geheimen › Nieuw clientgeheim (24 maanden; zet de vervaldatum in je agenda). Kopieer de **waarde**.
4. API-machtigingen › Microsoft Graph › Gedelegeerd: `Calendars.Read`, `Calendars.ReadWrite`, `User.Read`,
   `offline_access`, `openid`, `email`. Klik in je eigen organisatie op **Beheerderstoestemming verlenen**.
5. Kopieer bij Overzicht de **toepassings-id (client-id)**.

Bij andere organisaties (Upper Spire, gemeente Helmond) moet hun beheerder de app goedkeuren: Microsoft staat gebruikers
standaard niet meer toe om zelf agendatoegang aan een app te geven. Op Agenda › Koppelingen staat een link voor die
beheerder. Komt die toestemming er niet, gebruik dan een agendalink (ICS) of de raadsagenda uit Notubiz.

## Bram: mail via dezelfde apps

Bram gebruikt de apps die je voor Clara hebt gemaakt, met hetzelfde terugkeeradres. Hij vraagt wel een eigen
toestemming voor mail en bewaart een eigen token; Clara krijgt geen toegang tot je mail. Eenmalig:

**Google** (console.cloud.google.com, hetzelfde project):

1. API's en services: zet de **Gmail API** aan.
2. Google Auth Platform › Data access: voeg de scopes `.../auth/gmail.modify` en `.../auth/gmail.send` toe. Bij een Internal-app is geen
   verificatie nodig; bij External zie je bij het koppelen een waarschuwing dat de app niet geverifieerd is.

**Microsoft** (entra.microsoft.com, dezelfde app-registratie):

1. API-machtigingen › Microsoft Graph › Gedelegeerd: voeg `Mail.ReadWrite`, `Mail.Send` en `MailboxSettings.Read` toe.
2. Klik in je eigen organisatie op **Beheerderstoestemming verlenen**. Bij andere organisaties moet hun beheerder de
   app opnieuw goedkeuren (de link staat bij Agenda-instellingen › Agenda toevoegen).

Koppel daarna de accounts bij Post › Instellingen. Bram bewaart alleen afzender, onderwerp, een kort fragment en zijn
oordeel. Staat "Claude mag de inhoud lezen" aan, dan gaat de tekst van elk nieuw bericht (hooguit 4000 tekens) één keer
naar Claude (licht model); het verbruik telt mee in het maandplafond.

## Administratie: Exact Online en Mollie

Buurmanitor leest de administratie van Neighbour Holding in Exact Online en de details van Mollie, en rekent de btw
per maand na. Aangeleverde facturen boekt hij in Exact na akkoord (zie hieronder).

1. In Exact: Import/Export > Overige > App-registraties > Nieuw. Applicatie naam `Buurmanitor`, Redirect URI
   `https://buurmanitor.neighbour.nu/exact/terug`. Na Opslaan toont Exact de Client ID en het Client secret.
2. In Mollie (optioneel): een geavanceerd toegangstoken, API-modus Live en zonder profiel, met alleen `payments.read`,
   `profiles.read`, `settlements.read`, `balances.read` en `invoices.read`.
3. Op de server: `bash ~/buurmanitor/app/deploy/administratie.sh` (geheimen worden niet getoond).
4. In de portal: Administratie > Koppelen met Exact, inloggen bij Exact. Daarna haalt Buurmanitor alles op;
   daarna elke nacht om 04.45 uur, of met de knop Nu bijwerken.

Overdag (7 tot 22 uur) kijkt Buurmanitor elk uur of Exact nieuwe betalingen van de bank heeft (`app/exact/bank.py`, taak
`administratie_bank`). De knop Ophalen bij een bankrekening in Exact zit niet in de API. De knop Ophalen in Exact in Buurmanitor opent
daarom het beginscherm van Exact, waar Martijn zelf klikt; Buurmanitor kijkt dan hooguit een kwartier elke minuut mee.

Tokens staan versleuteld in de database (kluis). Ophalen gaat via het sync-endpoint van Exact (alleen wat nieuw of
gewijzigd is). Bankregels die nog op de tussenrekening van hun dagboek staan, zijn de regels die nog verwerkt moeten
worden.

Bovenaan elke pagina van Administratie staat een menu (`_administratie_menu.html`) met tellers voor wat er nog te doen is
(`app/exact/menu.py`): stukken, betalingen zonder factuur, declaraties en een btw-aangifte die nog ingediend moet worden.

### Btw-aangifte invullen

Administratie > Btw-aangifte invullen (`app/exact/aangifte.py`) toont per vak welk bedrag Martijn bij Mijn Belastingdienst
Zakelijk invult: hele euro's, afgerond in zijn voordeel. Bovenaan staat wat eerst nog moet (facturen, stukken, Stripe, cijfers
die niet vers zijn). Is er na het indienen van een eerdere maand nog iets in Exact veranderd, dan staat dat er als correctie; tot
en met 1.000 euro btw mag die mee, daarboven moet een suppletie. Na "Ik heb deze aangifte ingediend" bewaart Buurmanitor de
cijfers (tabel `adm_aangifte`) en vergelijkt hij latere wijzigingen daarmee. Voor maanden van voor die tijd geldt Petra's Excel.
Eigen regels en correcties staan in `adm_aangifte_extra`. De pdf
die de Belastingdienst na het verzenden geeft, kan worden geüpload (op Administratie of bij de maand): Buurmanitor leest de
maand en de bedragen eruit, controleert of ze optellen, meldt wat anders is dan verwacht en bewaart de pdf. Buurmanitor
verstuurt zelf niets naar de Belastingdienst.

Het archief (`/administratie/aangifte/archief`) toont alle ingediende aangiftes per jaar, met de pdf. Oudere pdf's kunnen daar met
meer tegelijk worden ingelezen. Zo'n oudere maand krijgt `archief = true` en telt niet mee bij de correcties. Is niet bewaard wat er is
ingevuld, dan staat dat er; het archief vult dat niet aan met de huidige cijfers uit Exact.

Administratie > Privégebruik auto's (`app/exact/autos.py`, tabellen `adm_auto` en `adm_auto_jaar`) rekent de btw over privégebruik van
de auto's van de zaak uit voor vak 1d in de aangifte over december: 2,7% of 1,5% van de cataloguswaarde naar dagen, of het werkelijke
gebruik bij een kilometeradministratie, met de afgetrokken btw als maximum. Een auto toevoegen gaat op kenteken; de gegevens komen uit
de open data van de RDW. Pas na een klik staan de bedragen in `adm_aangifte_extra`. ZAAM boekt ze in Exact bij de jaarafsluiting.

### Een factuur betalen

Bij een inkoopfactuur die nog niet betaald is, staat de knop "Betalen met je bankapp" (`app/exact/betalen.py`). Het scherm toont een
EPC-QR-code (SEPA-overboeking) met rekeningnummer, naam, bedrag en omschrijving; ASN (voorheen SNS), ING, Knab en bunq kunnen die scannen.
Buurmanitor heeft geen toegang tot de bank: Martijn keurt de betaling zelf goed. Vooraf controleert Buurmanitor het controlegetal
van de IBAN, of het nummer afwijkt van dat in Exact (fraude), of er al betaald is en of de leverancier automatisch incasseert.

### Declaraties (privé betaald)

Zakelijke aankopen die Martijn met zijn eigen creditcard betaalt, levert hij aan bij Administratie > Declaraties, of via de
Telegram-bot met "declaratie" als bijschrift; bij een gewoon stuk kan het ook met de knop "Privé betaald". Elke bon wordt uitgelezen
en krijgt een eigen rekening en btw-code. Na akkoord wordt een maand één inkoopboeking op Martijns eigen relatie (`app/exact/declaratie.py`,
nummer `DECL-2026-12`), met alle bonnen als bijlage; het totaal is het bedrag dat hij naar zichzelf overmaakt. Buurmanitor betaalt niets.
Boven 100 euro vraagt hij of de factuur op naam van Neighbour Holding staat, want anders is de btw niet aftrekbaar. Bij vreemde valuta
of fooi vult Martijn in wat er in euro is afgeschreven. Is de btw-aangifte van een maand al ingediend, dan gaat de bon mee in de
eerste maand die nog open is.

Een stapel mag in één keer (slepen, kiezen of als zip, tot 200 bestanden). De browser stuurt hem in porties van vijf; bij meer dan drie bonnen
hoort daar een bundel bij (tabel `adm_bundel`) en komt er één Telegram-bericht voor de hele stapel. Vragen beantwoord je in de lijst, zo nodig
in één keer voor alle bonnen van dezelfde leverancier.

Bij Declaraties staan ook de laatste vier cijfers van Martijns eigen kaarten (instelling `adm_prive_kaarten`). Staat zo'n kaart op een
inkoopfactuur, dan zet `verwerken.herken_prive` hem na het uitlezen vanzelf bij de declaraties, hoe hij ook binnenkwam.

Geboekte declaraties sparen op tot Martijn ze uitbetaalt. Dat gaat met één QR-code voor alle geboekte declaraties die nog open staan (of de aangevinkte), met de nummers in de omschrijving. Buurmanitor herkent de betaling
aan die nummers en het totaal, ook als het er meer zijn (`declaratie.uitbetaling`), en laat zien of er in Exact nog afgeletterd moet worden.

### Stukken aanleveren en boeken (fase 2 en 3)

Facturen en bonnetjes komen binnen via Administratie > Stukken (upload), een foto of pdf naar de Telegram-bot van
Buurmanitor, een mailregel bij Post > Regels met de actie "naar Administratie", en de digitale postbus van Exact
(elk half uur, inkoopfacturen die nog niet geboekt zijn). Elke twee minuten leest Buurmanitor nieuwe stukken uit:
een e-factuur (UBL) precies, een pdf of foto via Claude. Dan volgt het voorstel: relatie (op btw-nummer of naam),
rekening en btw-code (eerst wat Martijn eerder voor die relatie koos, dan hoe de relatie in Exact geboekt is, anders
een vraag met de rekeningen die Claude voorstelt). Bij twijfel komt er een vraag in Telegram en op het scherm:
nieuwe relatie, buitenland (verlegd 4a/4b), representatie of privé, bedragen die niet kloppen, een mogelijk dubbele
factuur.

Boeken gebeurt pas na akkoord (knop in Telegram of op het scherm), of zonder klik voor een relatie waarvoor
automatisch boeken aanstaat. Vlak voor het boeken kijkt Buurmanitor in Exact of de factuur er al staat (zelfde relatie
en factuurnummer, of het postbusdocument is al geboekt), want Petra boekt ook nog. Daarna: relatie aanmaken als dat
moet, pdf als document, de boeking (PurchaseEntries of SalesEntries), en de boeking teruglezen ter controle. Er gaat
alleen POST naar Exact; Buurmanitor wijzigt en verwijdert niets. Valt de verbinding weg tijdens het boeken, dan wordt
er niet opnieuw verstuurd. Alles staat in het logboek (tabel `adm_log`).

Betalingen zonder factuur (Administratie > Betalingen zonder factuur): de bankregels uit de maanden waarvan de
btw-aangifte nog niet is ingediend (tabel `adm_btw_ingediend`: aangevinkt door Martijn, of gezien aan "OB.<MND>.<JJ>"
in een betaling of teruggaaf van de Belastingdienst; zonder gegevens geldt de termijn: eind van de maand erna) die
in Exact nog niet verwerkt zijn (uitgaand en ontvangen), naast de openstaande posten (PayablesList en
ReceivablesList, elke nacht, met Nu bijwerken en na elke boeking van een stuk opgehaald). Staat er een factuur met hetzelfde bedrag (en liefst
dezelfde naam), dan hoeft alleen nog afgeletterd te worden: dat doet Martijn in Exact (Financieel > Bank en kas >
Afschriften > Af te handelen), want dat kan niet via de API. Anders: factuur ontbreekt, met een uploadknop. Een
factuur die bij een betaling is geüpload, wordt als betaald gezien en gecontroleerd op bedrag en richting. Bankkosten,
belasting en eigen rekening zet Martijn op "geen factuur nodig", met een vaste reden (geen bon, privé, belasting,
salaris, eigen rekening, bankkosten, uitbetaling Mollie of Stripe, terugbetaling, anders) en wat er in Exact mee moet
(tabel `adm_bank`).

Wanneer een bankregel "open" is: Exact boekt elke mutatie met twee regels, de bank en de tegenrekening. Open is hij zonder
tegenrekening, op "nog te matchen" of vraagposten, of op crediteuren of debiteuren zolang de betaling zelf nog in de
openstaande posten staat. Direct op kosten, rekening-courant of kruisposten, of afgeletterd tegen een factuur: verwerkt. Uitzondering: een betaling
aan een ander die Exact op kruisposten zet, blijft open; daar horen alleen eigen rekeningen en Mollie, Stripe of PayPal.
Is er een factuur geboekt bij een betaling die al direct op kosten stond, dan staat hij onder "Mogelijk dubbel in de kosten".
Dat geldt ook als er nog een inkoopfactuur openstaat met hetzelfde bedrag en dezelfde naam, van op of voor de betaaldatum.
Met "Is niet dubbel" verdwijnt de melding voor die combinatie van betaling en factuur (tabel `adm_niet_dubbel`).

Het overzicht van Administratie is een dashboard (`app/exact/dashboard.py`): banksaldo, omzet, te ontvangen (met wat over tijd is), te betalen en btw,
alles uit de al opgehaalde boekingen. Koppelingen, ophalen, leveranciers en btw-codes staan bij Administratie > Instellingen.

Taken en Administratie (`app/exact/taken.py`): elke 10 minuten en na een klik op "overgemaakt" rondt Buurmanitor taken af waarvan de factuur aantoonbaar
betaald is (of de btw-aangifte ingediend, of het loon overgemaakt). Bij twijfel staat er een vraag op de taak.

Factureren (Administratie > Factureren, `app/exact/verkoop.py`): verkoopfacturen opstellen op het scherm, uit een opdracht in gewone woorden (ook via
Telegram met `Factuur:` ervoor) of uit een offerte (upload, of Telegram met "offerte" in het bijschrift). Claude leest de offerte; elke termijn wordt een
factuur met een datum of moment. Niets gaat naar Exact zonder akkoord op het voorbeeld. Dan: open factuur (salesinvoice/SalesInvoices), totaal
vergelijken, definitief maken (PrintedSalesInvoices, zonder mail vanuit Exact), pdf ophalen en een concept met de pdf in de postbus (Gmail of Outlook) van het gekozen afzendadres. Sjabloon in Exact: standaard zonder G-rekening, of ZEROHERO als de factuur daarover gaat. Omschrijving hooguit
25 tekens, langere tekst in Opmerkingen. Versturen doet Martijn.
Elke 10 minuten zoekt Buurmanitor bij Verzonden (alleen lezen) naar de mail met de factuur als bijlage, en toont datum en link.

Lonen (Administratie > Lonen, `app/exact/lonen.py`): de loonstroken van Loket.nl uitlezen en per medewerker het nettoloon overmaken met een
QR-code, net als bij facturen. Het uitlezen gebeurt op de server, zonder Claude; de pdf wordt niet bewaard (tabellen `adm_loon` en
`adm_loon_persoon`, rekeningnummer versleuteld in de kluis). Een loonstrook die bij Stukken, per mail of via Telegram binnenkomt, wordt herkend en
gaat vanzelf naar Lonen. Of een loon betaald is, blijkt uit de bank: zelfde bedrag en dezelfde maand in de omschrijving.

Loonjournaalposten boekt Buurmanitor niet: die verwerkt de accountant (ZAAM) aan het eind van het jaar in Exact.

Toewijzingsregels (Administratie > Toewijzingsregels): vaste bankposten zonder factuur (salaris, belasting, eigen
rekening, bankkosten). Buurmanitor kijkt hoe de bankregels van de laatste anderhalf jaar verwerkt zijn: komt dezelfde
omschrijving of tegenpartij minstens drie keer voor en is hij in minstens 80% van de gevallen op dezelfde rekening
geboekt, dan wordt het een voorstel. Na akkoord maakt Claude de regel in Exact aan (Financieel > Bank en kas >
Afschriften > Toewijzingsregels); de API daarvoor is nog beta en wordt niet gebruikt. Afletteren gebeurt op dezelfde
manier: op verzoek loopt Claude de lijst "alleen nog afletteren" in Exact af terwijl Martijn meekijkt.

Facturen uit Google Drive (bovenaan Betalingen zonder factuur): elk half uur leest Buurmanitor de nieuwe bestanden in
de Drive-map waar Bram de factuurbijlagen opslaat (standaard de map uit die regel van Bram, aan te passen). Uit de pdf
haalt hij de tekst en de bedragen, zonder Claude (tabel `adm_drive`). Per betaling zonder factuur staan de best
passende bestanden erbij (zelfde bedrag, naam in de bestandsnaam of bovenaan de factuur, datum in de buurt) met een
knop Koppelen. Met automatisch koppelen gaat een factuur die duidelijk past (bedrag en naam, en geen tweede kandidaat
die bijna even goed is) meteen als stuk naar die betaling; boeken gebeurt ook dan pas na akkoord.

Een factuur over meer rekeningen (leaseprijs en brandstof): elke regel in het voorstel kan een eigen rekening en omschrijving
hebben, en met "Regel toevoegen" splits je een regel. Herkent Claude bij het uitlezen verschillende soorten kosten (`posten`,
alleen als ze samen precies op de factuur uitkomen), dan staat er een knop om ze te verdelen. Na het boeken onthoudt
Buurmanitor per relatie welke post op welke rekening hoort (`adm_regels.posten`) en verdeelt hij ze de volgende keer zelf.

Verschil tussen factuur en betaling (stuk dat bij een betaling hoort): is er meer of minder betaald dan op de factuur
staat, dan vraagt Buurmanitor wat dat is, in Telegram en op de pagina van het stuk. Fooi (zelfde rekening als de bon),
afronding (rekenverschillen of betalingsverschillen), privé (rekening-courant) of een zelf gekozen rekening: dan komt
er een extra regel zonder btw in de boeking, zodat die gelijk is aan de betaling en zonder restant af te letteren is.
"Niet meeboeken" laat de boeking zoals de factuur is (deelbetaling, of nog een factuur bij dezelfde betaling). De
extra regel telt niet mee in wat Buurmanitor voor de relatie onthoudt.

Relatie aanvullen: op de pagina van een stuk staat wat de factuur zegt naast wat Exact van de relatie weet (btw-nummer,
KvK, adres, e-mail, IBAN). Met de knop Aanvullen in Exact vult Buurmanitor alleen lege velden in (een PUT op de
relatie) en voegt hij het IBAN toe als dat er nog niet is. Wat al in Exact staat, wordt nooit overschreven; vlak voor
het aanvullen leest Buurmanitor de relatie opnieuw uit Exact.

Betalingen koppelen aan facturen in Exact: bij een betaling zonder factuur kan Martijn een openstaande factuur uit
Exact kiezen (ontvangsten: verkoopfacturen; betalingen: inkoopfacturen; facturen met hetzelfde bedrag en dezelfde naam
bovenaan). Buurmanitor legt dat vast (`adm_bank`, status 'factuur') en zet de betaling bij "alleen nog afletteren",
met een melding als het bedrag afwijkt (deelbetaling). Afletteren zelf gebeurt in Exact. Via de koppeling kan dat niet:
de REST-API heeft er niets voor, en de XML-API (MatchSets) geeft 403 voor apps die na 1 november 2026 zijn aangemeld (geprobeerd op 26-12-2026).

Openstaande verkoopfacturen (Administratie > Openstaande verkoopfacturen): de openstaande posten uit verkoopdagboeken,
met vervaldatum, dagen te laat, totalen per ouderdom en per klant, en of er al een ontvangst lijkt te zijn
(zelfde bedrag, of gekoppeld). Bij een te late factuur zet Buurmanitor een herinnering klaar als conceptmail in de
gekozen postbus, met de pdf van de factuur als bijlage (`herinnering.py`, `adm_herinnering`). De pdf komt uit de eigen facturen
of uit de documenten in Exact, en alleen als het document van dezelfde klant is. Zonder pdf komt er geen concept. Versturen doet
Martijn zelf.

Per openstaande verkoopfactuur kan Martijn ook: koppelen aan een betaling (Mollie-betalingen uit `mollie_items` en
open ontvangsten in de bank met hetzelfde bedrag, met het factuurnummer of de klantnaam in de omschrijving bovenaan),
of afschrijven als oninbaar (bijvoorbeeld bij faillissement). Afschrijven boekt na akkoord een verkoopcreditnota op de
klant voor het open bedrag, met dezelfde btw-code als de factuur (dan verlaagt hij de btw in rubriek 1a) of zonder
btw-correctie, op de rekening voor oninbare debiteuren. Factuur en creditnota letter je daarna in Exact af. Beide
worden vastgelegd in `adm_debiteur` en tellen niet meer mee in de totalen.

Facturen uit de webwinkel hebben als omschrijving het ordernummer ("2678") en Mollie noemt de betaling "Order 2678".
Klopt dat nummer en het bedrag, dan is de match zeker ("Koppel deze" doet ze in een keer). Een betaling met een ander
ordernummer, of van ruim voor de factuurdatum, wordt niet voorgesteld. Is er niets gevonden, dan staat erbij wat Mollie
over de order weet. "Ververs uit Exact" haalt eenmalig oudere Mollie-betalingen op, tot de oudste open webwinkelfactuur.

Bij Afschrijven kiest Martijn waarom: "Order geannuleerd" of "Factuur was onterecht" draait de omzet terug op de
rekeningen en btw-codes van de factuur zelf (boek en verzendkosten apart); "Oninbaar" boekt een verlies op de rekening
voor oninbare debiteuren. Een webwinkelorder staat standaard op geannuleerd, de rest op oninbaar.

Bij een gekoppelde Mollie-betaling staat of het geld ook op de bank is gekomen: de uitbetaling met datum, of "let op" als
de betaling is terugbetaald, gestorneerd, een test was of na 45 dagen nog niet is uitbetaald. Dan niet zomaar afletteren.
PayPal-betalingen gaan rechtstreeks naar de PayPal-rekening en zitten nooit in een Mollie-uitbetaling; dat staat erbij.

Stripe-uitbetalingen (Administratie > Stripe-uitbetalingen): de kaarten voor het Keeperscongres gaan via Ticket Tailor en
het eigen Stripe-account. Met een beperkte sleutel (`STRIPE_SLEUTEL`, alleen lezen) haalt Buurmanitor per storting op welke
kopers en kosten erin zitten, zoekt de bankregel in Exact erbij en de bestelling uit Ticket Tailor (via ZEROHERO). Er wordt
niets geboekt. Bewaard wordt de naam van de koper, geen e-mailadres of kaartgegevens.
Staat de verkoop van een storting nog niet in het verkoopboek (herkend aan relatie Stripe, bedrag en datum), dan boekt
Buurmanitor hem na akkoord (`stripe_boeken.py`): één verkoopboeking per storting op de relatie Stripe, per bestelling een
regel op omzet training/workshop met 21% btw inclusief (boeken bij het kaartje, sinds 1 januari 2027 16.06 uur: een aparte regel met 9%
op de omzetrekening voor boeken; op oudere facturen van Ticket Tailor staat 21% over alles), de kosten als minregel zonder btw op transactiekosten, datum de
dag van de laatste betaling. Het totaal is gelijk aan de storting. Als document gaat een eigen specificatie mee; de
facturen aan de kopers maakt Ticket Tailor zelf. Alleen voor maanden waarvan de btw-aangifte nog niet is ingediend.

Met "Geen match" verdwijnt een suggestie die zeker niet klopt (`adm_debiteur_nee`), ook bij Betalingen zonder factuur.
Heeft de betaler een heel andere naam dan de klant, dan geldt dat voor alle facturen van die klant, tenzij het
factuurnummer in de betaling staat. Lijken de namen op elkaar, dan geldt het alleen voor die ene factuur. Koppelen leert
ook: een betaler die eerder aan een klant is gekoppeld, komt hoger te staan. "Toon weer" draait de afwijzingen terug.

De knop "Ververs uit Exact" op dat scherm haalt alleen op wat het scherm nodig heeft (openstaande verkoopfacturen, nieuwe
boekingen en bankregels, Mollie). Wat in Exact is afgeletterd, verdwijnt dan uit de lijst.

De app-registratie in Exact heeft geen eigen rechten: Buurmanitor mag wat de gekoppelde gebruiker mag. Kan die
gebruiker zelf boeken, relaties aanmaken en documenten toevoegen, dan kan Buurmanitor dat ook.

## Overstap van Promonitor naar /politiek

Na `bijwerken.sh` staat de code klaar, maar draait Promonitor nog gewoon. De overstap gaat in twee stappen:

```
bash ~/buurmanitor/app/deploy/overstap-politiek.sh proef
bash ~/buurmanitor/app/deploy/overstap-politiek.sh overstap
```

- `proef` kopieert de database naar de cockpit en zet /politiek aan, zonder automatische taken. Promonitor blijft
  de echte; wat je in de proef verandert, gaat bij de overstap verloren. Opnieuw draaien geeft een verse kopie.
- `overstap` stopt Promonitor, maakt een laatste kopie, vergelijkt per tabel het aantal rijen, zet de automatische
  taken in /politiek aan, stuurt `promonitor.neighbour.nu` door naar `/politiek` (oude links blijven werken), laat
  de nachtelijke back-up uit de cockpit-database komen en zet de oude database stil. Lukt een stap niet, dan gaat
  alles terug naar Promonitor.
- `terug` zet alles terug zoals het was, inclusief wat je intussen in /politiek hebt gedaan.

Na de overstap niet meer `~/promonitor/app/deploy/bijwerken.sh` draaien. De oude database (volume van
`~/promonitor`) blijft bewaard voor `terug`; opruimen kan als alles een paar weken goed draait.

## Overstap van de Doellijn naar /zerohero

De database `doellijn` verhuist niet; alleen de app wisselt. Ook hier in twee stappen:

```
bash ~/buurmanitor/app/deploy/overstap-zerohero.sh proef
bash ~/buurmanitor/app/deploy/overstap-zerohero.sh overstap
```

- `proef` neemt de instellingen rechtstreeks over uit de container van de oude app (zonder dat ze in beeld komen) en
  zet /zerohero aan, zonder achtergrondtaken. Je werkt met de echte gegevens; n8n praat nog met de oude app.
- `overstap` stopt de oude app en geeft die in `~/cockpit/docker-compose.override.yml` het profiel `oud`, zodat een
  gewone `docker compose up -d` in `~/cockpit` hem niet meer start. De portal krijgt op het netwerk ook de naam
  `cockpit-app`, de achtergrondtaken gaan aan, vanuit de n8n-container wordt gecontroleerd dat `/intern` bij de
  portal uitkomt, en `cockpit.zerohero.one` stuurt door naar `/zerohero`. Lukt een stap niet, dan draait de oude
  Doellijn weer. De scripts in `~/cockpit/doellijn-app/deploy` stoppen daarna met een verwijzing hierheen.
- `terug` zet de oude Doellijn, het profiel en Caddy terug.

## Opruimen na beide overstappen

```
bash ~/buurmanitor/app/deploy/opruimen.sh
```

Controleert eerst dat Politiek en ZEROHERO in Buurmanitor werken en dat er een back-up van Politiek is, vraagt om
bevestiging (typ OPRUIMEN) en haalt dan weg: de oude Promonitor (containers, image, oude database en netwerk; eerst
nog een laatste back-up daarvan), de oude Doellijn-container en het image, en de build cache van Docker. Daarna
werkt `terug` in de overstapscripts niet meer. De databases in de cockpit en alle back-ups blijven staan.

## Back-up buiten de server

Elke nacht om 04:15 gaat een versleutelde kopie naar OVHcloud Object Storage (met restic): de databasedumps van
alle drie de apps, een volledige dump van de PostgreSQL van de cockpit (ook Miniflux), de n8n-gegevens, de
.env-bestanden, de Caddyfile, de docker-compose-bestanden en de Authelia-configuratie. Bewaard: 14 dagen, 8 weken,
12 maanden. De stand staat op de pagina Gezondheid; het logboek in `/var/log/buurmanitor-extern.log`.

Instellen (eenmalig):

1. In het beheerscherm van OVHcloud: Public Cloud, je project (of maak er een aan), Object Storage,
   Create Object Container. Kies Standard, een andere regio dan de server (bijvoorbeeld Frankfurt, `de`) en maak bij
   de stap gebruiker een nieuwe Object Storage-gebruiker aan. Noteer bij Object Storage users de access key en
   secret key.
2. Op de server: `bash ~/buurmanitor/app/deploy/extern.sh`. Het script vraagt regio, bucket en sleutels, maakt een
   wachtwoord voor de versleuteling (bewaar dat in je wachtwoordmanager), maakt de eerste kopie en zet de nachtelijke
   taak klaar.

Terugzetten (bijvoorbeeld op een nieuwe server, met het wachtwoord uit je wachtwoordmanager):

```
sudo apt install restic
export RESTIC_REPOSITORY=s3:https://s3.de.io.cloud.ovh.net/<bucket> AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
restic snapshots                      # vraagt om het wachtwoord
restic restore latest --target ~/terug
```

## Tests

```
pip install -r requirements.txt pytest httpx
bash tests/alles.sh
```

Clara wordt getest met nagebootste antwoorden van Google, Microsoft en ICS; er is geen echt account nodig.
Met `TEST_DATABASE_URL`, `TEST_POLITIEK_DATABASE_URL` en `TEST_ZEROHERO_DATABASE_URL` naar drie lege, wegwerpbare
PostgreSQL-databases draaien ook de database-, scherm- en koppelingstests. `alles.sh` draait de portal, Politiek en de koppeling in aparte
processen, omdat ze bij het laden elk hun eigen instellingen uit de omgeving lezen. Voor ZEROHERO maakt de test zelf
de basistabellen aan uit `tests/zerohero/basis_schema.sql` (op de server bestaan die al).
