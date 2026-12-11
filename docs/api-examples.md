# PaySplit API: curl walkthrough

The full flow from sign-up to a completed split. Amounts are **kobo** (NGN 1 = 100 kobo).
Errors always look like `{"error": {"code": "...", "message": "...", "details": ...}}`.

```bash
export API=https://paysplit-api-eight.vercel.app   # or http://localhost:8000
```

## 1. Sign up and sign in

```bash
curl -s -X POST $API/v1/auth/signup -H 'Content-Type: application/json' \
  -d '{"email":"john@example.com","password":"Passw0rd123","full_name":"John Adamu"}'
# (the name matches the Dojah sandbox BVN record, "John Doe Adamu")
# -> {"access_token":"...","refresh_token":"...","expires_in":900,"session_id":"..."}

export TOKEN=<access_token>
curl -s -X POST $API/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"john@example.com","password":"Passw0rd123"}'

# New access token (the refresh token rotates)
curl -s -X POST $API/v1/auth/refresh -H 'Content-Type: application/json' -d '{"refresh_token":"<refresh_token>"}'

# Sessions, sign-out
curl -s $API/v1/auth/sessions -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/auth/logout -H "Authorization: Bearer $TOKEN"

# Password reset: a code is emailed
curl -s -X POST $API/v1/auth/password/forgot -H 'Content-Type: application/json' -d '{"email":"john@example.com"}'
curl -s -X POST $API/v1/auth/password/reset -H 'Content-Type: application/json' \
  -d '{"token":"<code from email>","new_password":"NewPassw0rd1"}'
```

## 2. Verify identity (opens the collection account)

```bash
# Tier 1: BVN or NIN (Dojah sandbox: BVN 22222222222, NIN 70123456789).
# The account's full_name must contain the first and last name on the ID.
curl -s -X POST $API/v1/kyc/identity -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"id_type":"bvn","id_number":"22222222222"}'

# Tier 2: selfie liveness + face match (base64 JPEG; a data: URI prefix is fine)
curl -s -X POST $API/v1/kyc/liveness -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"selfie_image\":\"$(base64 -w0 selfie.jpg)\"}"

curl -s $API/v1/kyc/status -H "Authorization: Bearer $TOKEN"
```

## 3. Collection account

```bash
curl -s $API/v1/collection-account -H "Authorization: Bearer $TOKEN"
# -> {"kind":"collection","account_number":"40046...","bank_name":"Wema bank","provider_status":"Active",...}
# (POST /v1/collection-account opens it again if opening failed during KYC; it is idempotent)
```

Send test salary with `python -m scripts.send_test_salary $API you@example.com 'Passw0rd123' 600000`
(credits the collection wallet from the HePaid sandbox balance), or by bank transfer to that account number
from the Monnify bank simulator (https://websim.sdk.monnify.com/#/bankingapp). HePaid then calls our webhook. Without webhooks, pick the
credit up with:

```bash
curl -s -X POST $API/v1/collection-account/sync -H "Authorization: Bearer $TOKEN"
```

## 4. Beneficiaries and savings wallets

```bash
curl -s $API/v1/banks -H "Authorization: Bearer $TOKEN"

# account_name is only used in HePaid test mode, where bank-name lookup is unavailable
curl -s -X POST $API/v1/beneficiaries -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"label":"Mum","bank_code":"058","account_number":"0123456789","account_name":"Grace Obi"}'

curl -s -X POST $API/v1/wallets -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Rainy day","target_kobo":100000000}'
```

## 5. Rules and schedule

```bash
# NGN 100,000 to Mum, first
curl -s -X POST $API/v1/rules -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Mum","kind":"fixed","amount_kobo":10000000,"destination_type":"beneficiary","beneficiary_id":"<id>","priority":1}'

# 10% to savings
curl -s -X POST $API/v1/rules -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Save 10%","kind":"percentage","basis_points":1000,"destination_type":"wallet","wallet_id":"<id>","priority":2}'

# Dry run for a NGN 600,000 salary
curl -s "$API/v1/rules/preview?amount_kobo=60000000" -H "Authorization: Bearer $TOKEN"

# Split on every credit, and on the 25th as a fallback
curl -s -X PUT $API/v1/me/pay-schedule -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"pay_day":25,"expected_income_kobo":60000000,"auto_split_on_credit":true}'
```

## 6. Run a split and follow the money

```bash
# Manual run. Repeating it with the same Idempotency-Key returns the same cycle.
curl -s -X POST $API/v1/cycles/run -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)"

curl -s $API/v1/cycles -H "Authorization: Bearer $TOKEN"
curl -s $API/v1/cycles/<cycle_id> -H "Authorization: Bearer $TOKEN"        # payouts and their status
curl -s "$API/v1/payouts?status=failed" -H "Authorization: Bearer $TOKEN"
curl -s $API/v1/payouts/<payout_id>/receipt -H "Authorization: Bearer $TOKEN"
```

## 7. Dashboard, balances, history, statements, reconciliation

```bash
# One call for the home screen: verification and limits, balances, account details, next split, recent activity
curl -s $API/v1/dashboard -H "Authorization: Bearer $TOKEN"

# Balances are derived from the ledger
curl -s $API/v1/balances -H "Authorization: Bearer $TOKEN"

# History: paginated and filterable (status, kind, account, text search, date range)
curl -s "$API/v1/transactions?limit=20" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/transactions?status=failed&from=2026-12-01T00:00:00Z" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/transactions?account=collection&q=Tithe" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/payouts?status=retrying&destination_type=beneficiary" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/statements?account=collection&from=2026-12-01T00:00:00Z" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/statements?account=<wallet_id>&format=csv" -H "Authorization: Bearer $TOKEN" -o statement.csv
curl -s $API/v1/collection-account/reconcile -H "Authorization: Bearer $TOKEN"
```

## 8. Notifications, audit log and data export

```bash
curl -s "$API/v1/notifications?unread_only=true" -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/notifications/read-all -H "Authorization: Bearer $TOKEN"
curl -s $API/v1/me/audit-log -H "Authorization: Bearer $TOKEN"

# Everything PaySplit holds about you, as one JSON file
curl -s $API/v1/me/export -H "Authorization: Bearer $TOKEN" -o my-data.json
```

## Jobs (not for clients)

```bash
# Scheduler tick: due splits, payout retries, transfer polling, upcoming-split reminders, monthly summaries
curl -s -X POST $API/v1/internal/cron -H "X-Cron-Secret: $CRON_SECRET"
```

## Health

```bash
curl -s $API/health         # the process is up
curl -s $API/health/ready   # the database answers (503 if not)
```
