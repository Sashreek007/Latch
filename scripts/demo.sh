#!/usr/bin/env bash
# A worker is killed in the middle of a refund. Another one finishes it, and it's only paid once.
#
#   scripts/demo.sh
set -euo pipefail
cd "$(dirname "$0")/.."

export LATCH_LEASE=5 # seconds, so that you don't have to wait for 30
unset LATCH_WORKER # so that the worker's name is its process number, which kill needs
folder=$(mktemp -d)
touch "$folder"/{service,first,second}
trap 'kill $(jobs -p) 2> /dev/null || true; rm -r "$folder"' EXIT

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
indent() { sed -u -E 's/^(.{0,97}).*/   \1/'; } # and cut lines that are too long
until_it_says() { until grep -q "$1" "$folder/$2"; do sleep 0.1; done; }
worker() { uv run latch work > >(tee "$folder/$1" | indent) 2>&1 & } # no pipe, so that kill finds it

echo "Starting Postgres. The first time, this takes a minute."
docker compose up --wait > "$folder/docker" 2>&1 || { tail -1 "$folder/docker" >&2; exit 1; }
uv run latch migrate > /dev/null

say "1. A customer wants \$8 back"
PORT=0 uv run python -m examples.services.payments > "$folder/service" &
until_it_says http service
PAYMENTS_URL=$(awk '{print $3; exit}' "$folder/service")
export PAYMENTS_URL
curl -sS -X POST "$PAYMENTS_URL/lose-next-reply" > /dev/null
uv run latch start refunds "My mug arrived broken" | indent

say "2. A worker sends the refund"
worker first
until_it_says Refund service
kill -9 "$(sed -n 's/^Worker \([0-9]*\).*/\1/p' "$folder/first")"
sleep 0.5

say "3. kill -9. The money is gone, and the worker never heard about it"
indent < "$folder/service"

say "4. Another worker takes over as soon as the lease is over"
worker second
until_it_says run_finished second
sleep 0.5

say "5. What the payment service really did"
curl -sS "$PAYMENTS_URL" | indent

say "That's it. What's next?"
echo "   Try all five kinds of tools:  examples/README.md"
echo "   Stop Postgres again:          docker compose down"
