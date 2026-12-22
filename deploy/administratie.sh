#!/usr/bin/env bash
# Administratie klaarzetten: de app in Exact Online en (optioneel) een Mollie-token met alleen leesrechten.
#
#   bash ~/buurmanitor/app/deploy/administratie.sh
#
# - Exact: maak eerst in Exact een app-registratie (Import/Export > Overige > App-registraties > Nieuw) met als
#   Redirect URI https://<portal>/exact/terug. Exact toont daarna de Client ID en het Client secret.
# - Mollie: maak in het Mollie-dashboard een geavanceerd toegangstoken (begint met access_), API-modus Live, zonder
#   profiel, met alleen deze rechten: payments.read, profiles.read, settlements.read, balances.read en invoices.read.
# - Stripe: maak in het Stripe-dashboard (Developers > API keys) een beperkte sleutel (restricted key, begint met rk_live_)
#   met alleen leesrecht (Read) op Balance, Balance transaction sources, Payouts en Charges. De gewone geheime sleutel (sk_) weigert dit script.
# Geheimen zie je niet terwijl je ze plakt. Leeg laten (Enter) houdt de huidige waarde.
set -euo pipefail
BM=~/buurmanitor
ENV=$BM/.env
HULP="python3 $BM/app/deploy/envbestand.py"
[ -f "$ENV" ] || { echo "$ENV bestaat niet. Is Buurmanitor geïnstalleerd?"; exit 1; }
if ! $HULP heeft "$ENV" KLUIS_SLEUTEL; then
  echo "Er is nog geen kluissleutel (voor de tokens). Draai eerst: bash $BM/app/deploy/clara.sh"
  exit 1
fi

vraag() {  # vraag NAAM "omschrijving" geheim(0/1) [verwacht voorvoegsel]
  local w
  if [ "$3" = 1 ]; then read -r -s -p "$2 (wordt niet getoond, Enter = niet wijzigen): " w; echo
  else read -r -p "$2 (Enter = niet wijzigen): " w; fi
  w=$(printf '%s' "$w" | tr -d '[:space:]')
  if [ -n "$w" ]; then
    if [ -n "${4:-}" ] && [[ "$w" != "$4"* ]]; then
      echo "   Dit lijkt niet te kloppen (verwacht begint met '$4'). Niet opgeslagen."; return
    fi
    printf '%s\n' "$w" | $HULP zet "$ENV" "$1"; echo "   $1 opgeslagen."
  fi
}

PORTAL=$(grep -m1 '^PORTAL_HOST=' "$ENV" | cut -d= -f2- | tr -d "'\"")
echo "== Exact Online"
echo "   Redirect URI in de app-registratie: https://${PORTAL:-buurmanitor.neighbour.nu}/exact/terug"
vraag EXACT_CLIENT_ID "Exact Client ID (een GUID met streepjes)" 0
vraag EXACT_CLIENT_SECRET "Exact Client secret" 1

echo
echo "== Mollie (optioneel; alleen lezen)"
vraag MOLLIE_TOKEN "Mollie toegangstoken (begint met access_)" 1 access_

echo
echo "== Stripe (optioneel; alleen lezen, voor de kaartverkoop)"
vraag STRIPE_SLEUTEL "Stripe beperkte sleutel (begint met rk_live_)" 1 rk_live_

chmod 600 "$ENV"
cd "$BM" && docker compose up -d app >/dev/null 2>&1
echo
echo "KLAAR. Buurmanitor start opnieuw. Open Administratie in de portal en klik op 'Koppelen met Exact'."
