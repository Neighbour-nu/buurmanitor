#!/usr/bin/env bash
# Alle tests, elk deel in een eigen proces: de portal en de werkruimtes lezen bij het laden hun instellingen uit de
# omgeving, dus in één pytest-proces zitten ze elkaar in de weg.
#
#   bash tests/alles.sh
#
# Met TEST_DATABASE_URL, TEST_POLITIEK_DATABASE_URL en TEST_ZEROHERO_DATABASE_URL (drie lege, wegwerpbare
# databases) draaien ook de database-, scherm- en koppelingstests; zonder worden die overgeslagen.
set -euo pipefail
cd "$(dirname "$0")/.."
fout=0
for deel in tests/test_kern.py tests/test_clara.py tests/test_bram.py tests/test_bijlagen.py tests/test_taken.py tests/test_noor_bestand.py tests/test_standup.py tests/test_iris_agenda.py tests/test_iris_verbeteringen.py tests/test_taak_bijlagen.py tests/test_vera.py tests/test_jesse.py tests/test_aankondigen.py tests/test_crm.py tests/test_crm_relaties.py tests/test_administratie.py tests/test_administratie_boeken.py tests/test_overzichten.py tests/test_advies.py tests/test_signaal.py tests/test_taken_google.py tests/test_chats.py tests/test_keepersnieuws.py tests/test_n8n_telegram.py tests/politiek tests/test_portal_politiek.py tests/zerohero tests/test_portal_zerohero.py; do
  echo "== $deel"
  python -m pytest -q "$deel" || fout=1
done
[ "$fout" = 0 ] && echo "ALLE TESTS GOED" || { echo "ER ZIJN FOUTEN"; exit 1; }
