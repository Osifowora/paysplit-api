# PaySplit API: curl walkthrough

The full flow from sign-up to a completed split. Amounts are **kobo** (NGN 1 = 100 kobo).
Errors always look like `{"error": {"code": "...", "message": "...", "details": ...}}`.

```bash
export API=https://paysplit-api-eight.vercel.app   # or http://localhost:8000
```

## 1. Sign up and sign in

```bash
curl -s -X POST $API/v1/auth/signup -H 'Content-Type: application/json' \
  -d '{"first_name":"John","last_name":"Adamu","email":"john@example.com","password":"Passw0rd123","confirm_password":"Passw0rd123"}'
# (the name matches the Dojah sandbox BVN record, "John Doe Adamu")
# -> {"access_token":"...","refresh_token":"...","expires_in":900,"session_id":"..."}

export TOKEN=<access_token>

# Verify the email with the 6-digit code that was emailed. Until then, everything except these
# calls, GET /v1/me and GET /v1/onboarding answers 403 email_unverified.
curl -s -X POST $API/v1/auth/email/verify -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"code":"123456"}'
curl -s -X POST $API/v1/auth/email/resend -H "Authorization: Bearer $TOKEN"

# Where am I in onboarding? (each step, the next one, and what stays locked until KYC)
curl -s $API/v1/onboarding -H "Authorization: Bearer $TOKEN"

# Profile setup: country and a phone number valid for it (stored as +234...)
curl -s $API/v1/countries
curl -s -X PATCH $API/v1/me -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"country":"NG","phone":"08031234567"}'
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
# Tier 1: one of the profile country's documents; Nigeria: BVN or NIN (Dojah sandbox: BVN 22222222222,
# NIN 70123456789). Your first and last name must match the name on the ID.
curl -s -X POST $API/v1/kyc/identity -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"id_type":"bvn","id_number":"22222222222"}'

# Tier 2: selfie liveness + face match (base64 JPEG; a data: URI prefix is fine)
curl -s -X POST $API/v1/kyc/liveness -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d "{\"selfie_image\":\"$(base64 -w0 selfie.jpg)\"}"

# status: not_started | in_progress | pending_review | action_required | approved | rejected | reverification_required
curl -s $API/v1/kyc/status -H "Authorization: Bearer $TOKEN"
```

## 3. Collection account

```bash
curl -s $API/v1/collection-account -H "Authorization: Bearer $TOKEN"
# -> {"kind":"collection","account_number":"40046...","bank_name":"Wema bank","provider_status":"active",...}
# (POST /v1/collection-account opens it again if opening failed during KYC; it is idempotent)
```

Send test salary with `python -m scripts.send_test_salary $API you@example.com 'Passw0rd123' 600000`
(credits the collection wallet from the HePaid sandbox balance), or by bank transfer to that account number
from the Monnify bank simulator (https://websim.sdk.monnify.com/#/bankingapp). HePaid then calls our webhook. Without webhooks, pick the
credit up with:

```bash
curl -s -X POST $API/v1/collection-account/sync -H "Authorization: Bearer $TOKEN"
```

## 4. Beneficiaries and wallets (allowed before KYC)

```bash
curl -s $API/v1/banks -H "Authorization: Bearer $TOKEN"

# account_name is only used in HePaid test mode, where bank-name lookup is unavailable
curl -s -X POST $API/v1/beneficiaries -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"label":"Mum","category":"family","narration":"Upkeep","bank_code":"058","account_number":"0123456789","account_name":"Grace Obi"}'

# Details: masked account number, linked rule, transfer history (?reveal=true shows the number, audited)
curl -s $API/v1/beneficiaries/<id> -H "Authorization: Bearer $TOKEN"

# Category: savings | emergency | rent | bills | education | travel | investment | other. The target is optional
# and informational. Before KYC the wallet is saved as pending and opens at the bank once you're verified.
curl -s -X POST $API/v1/wallets -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Rainy day","category":"emergency","target_kobo":100000000}'

# Details: balance, target progress, linked rule, totals, pending moves and recent activity
curl -s $API/v1/wallets/<id> -H "Authorization: Bearer $TOKEN"

# Move to Salary Account: review, then move (idempotent on the key; no fee)
curl -s "$API/v1/wallets/<id>/move-to-salary?amount_kobo=500000" -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/wallets/<id>/move-to-salary -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" -H 'Content-Type: application/json' -d '{"amount_kobo":500000}'
```

## 5. Rules and expected salary date

```bash
# One rule per wallet or beneficiary, saved as a draft (a second rule for the same destination gets 409
# destination_has_rule with the existing rule's id). Priority 1 runs first, 10 last.
curl -s -X POST $API/v1/rules -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Mum","kind":"fixed","amount_kobo":10000000,"destination_type":"beneficiary","beneficiary_id":"<id>","priority":1}'

# Review it (destination, method, value, priority, whether it can run and why not), then activate
curl -s $API/v1/rules/<rule_id> -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/rules/<rule_id>/activate -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/rules/<rule_id>/pause -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/rules/<rule_id>/resume -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/rules?status=active" -H "Authorization: Bearer $TOKEN"

# 10% to savings
curl -s -X POST $API/v1/rules -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Save 10%","kind":"percentage","basis_points":1000,"destination_type":"wallet","wallet_id":"<id>","priority":2}'

# Dry run for a NGN 600,000 salary
curl -s "$API/v1/rules/preview?amount_kobo=60000000" -H "Authorization: Bearer $TOKEN"

# Expected salary day (1-31; shorter months use their last day). It is shown on the dashboard and used for
# reminders, and never starts a split: splits run when salary is confirmed, or on Run Now.
curl -s -X PUT $API/v1/me/pay-schedule -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"expected_salary_day":25,"expected_income_kobo":60000000,"auto_split_on_credit":true}'
```

## 6. Run a split and follow the money

```bash
# Run Now: review what it would do with the income not yet split, then run it.
# Repeating it with the same Idempotency-Key returns the same execution.
curl -s $API/v1/cycles/preview -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/cycles/run -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)"

curl -s $API/v1/cycles -H "Authorization: Bearer $TOKEN"
# Execution status: pending | successful | partially_completed | failed. Each payout shows requested_kobo,
# available_kobo (what was left at its turn), allocated_kobo, status and the skip reason.
curl -s $API/v1/cycles/<cycle_id> -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/payouts?status=failed" -H "Authorization: Bearer $TOKEN"
curl -s $API/v1/payouts/<payout_id>/receipt -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/payouts/<payout_id>/receipt?format=pdf" -H "Authorization: Bearer $TOKEN" -o receipt.pdf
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
# type: salary_received | wallet_allocation | beneficiary_transfer | wallet_to_salary | fee | refund | reversal
curl -s "$API/v1/transactions?type=beneficiary_transfer&beneficiary_id=<id>" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/payouts?status=retrying&destination_type=beneficiary" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/statements?account=collection&from=2026-12-01T00:00:00Z" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/statements?account=<wallet_id>&format=csv" -H "Authorization: Bearer $TOKEN" -o statement.csv
curl -s "$API/v1/statements?format=pdf&from=2026-12-01T00:00:00Z" -H "Authorization: Bearer $TOKEN" -o statement.pdf
curl -s $API/v1/collection-account/reconcile -H "Authorization: Bearer $TOKEN"
```

## 8. Notifications, audit log and data export

```bash
curl -s "$API/v1/notifications?unread_only=true" -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/v1/notifications/read-all -H "Authorization: Bearer $TOKEN"
curl -s $API/v1/me/audit-log -H "Authorization: Bearer $TOKEN"

# Optional email topics (mandatory notices can't be switched off)
curl -s $API/v1/me/notification-preferences -H "Authorization: Bearer $TOKEN"
curl -s -X PUT $API/v1/me/notification-preferences -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"email":{"receipts":false}}'

# Everything PaySplit holds about you, as one JSON file
curl -s $API/v1/me/export -H "Authorization: Bearer $TOKEN" -o my-data.json
```

## 9. Admin API (separate accounts and tokens)

```bash
export ADMIN=$(curl -s -X POST $API/v1/admin/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"admin@example.com","password":"..."}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s $API/v1/admin/overview -H "Authorization: Bearer $ADMIN"     # users, verified, unverified, salary totals
curl -s "$API/v1/admin/users?q=john&eligible=true" -H "Authorization: Bearer $ADMIN"
curl -s $API/v1/admin/users/<user_id> -H "Authorization: Bearer $ADMIN"   # salary account, destinations, rules, splits
curl -s "$API/v1/admin/salary-transactions?test=false" -H "Authorization: Bearer $ADMIN"

# Test salary pay-in (sandbox keys only; verified users with a salary account only)
curl -s "$API/v1/admin/users/<user_id>/pay-in-review?amount_kobo=60000000" -H "Authorization: Bearer $ADMIN"
curl -s -X POST $API/v1/admin/pay-ins -H "Authorization: Bearer $ADMIN" -H "Idempotency-Key: $(uuidgen)" \
  -H 'Content-Type: application/json' -d '{"user_id":"<user_id>","amount_kobo":60000000}'
curl -s $API/v1/admin/runs -H "Authorization: Bearer $ADMIN"

# Profile and password
curl -s -X PATCH $API/v1/admin/me -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"first_name":"Ada","last_name":"Ops","phone":"+2348031234567"}'
curl -s -X POST $API/v1/admin/auth/password/forgot -H 'Content-Type: application/json' -d '{"email":"admin@example.com"}'
```

## Jobs (not for clients)

```bash
# Scheduler tick: unsplit confirmed income, payout retries, transfer polling, salary reminders, monthly summaries
curl -s -X POST $API/v1/internal/cron -H "X-Cron-Secret: $CRON_SECRET"
```

## Health

```bash
curl -s $API/health         # the process is up
curl -s $API/health/ready   # the database answers (503 if not)
```
