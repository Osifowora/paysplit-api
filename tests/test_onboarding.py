"""PRD onboarding: sign-up fields, email verification, profile setup, regional KYC and overall statuses."""
from tests.conftest import email_code, signup
from tests.test_api import verified_user

PW = {"password": "Passw0rd!", "confirm_password": "Passw0rd!"}


def _signup(client, **kw):
    return client.post("/v1/auth/signup", json={"email": "e@example.com", "first_name": "John", "last_name": "Adamu",
                                                **PW, **kw})


def test_signup_validates_names_passwords_and_duplicates(client):
    assert _signup(client, confirm_password="Passw0rd?").status_code == 422
    assert _signup(client, first_name="").status_code == 422
    assert _signup(client, password="short1", confirm_password="short1").status_code == 422
    r = _signup(client)
    assert r.status_code == 201
    assert _signup(client).json()["error"]["code"] == "email_taken"
    me = client.get("/v1/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"}).json()
    assert (me["first_name"], me["last_name"], me["full_name"], me["email_verified"]) == ("John", "Adamu",
                                                                                        "John Adamu", False)


def test_email_must_be_verified_before_anything_else(client, emails):
    h = signup(client, "v@example.com", verify=False)
    blocked = client.get("/v1/dashboard", headers=h)
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "email_unverified"
    assert client.patch("/v1/me", json={"country": "NG"}, headers=h).status_code == 403
    steps = client.get("/v1/onboarding", headers=h).json()
    assert steps["next_step"]["key"] == "email" and steps["steps"][1]["status"] == "blocked"

    first = email_code("v@example.com")
    wrong = "000000" if first != "000000" else "111111"
    r = client.post("/v1/auth/email/verify", json={"code": wrong}, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_code"
    assert client.post("/v1/auth/email/resend", headers=h).status_code == 202
    if email_code("v@example.com") != first:  # (a one-in-a-million repeat would make this check meaningless)
        r = client.post("/v1/auth/email/verify", json={"code": first}, headers=h)
        assert r.status_code == 400  # the old code stopped working
    r = client.post("/v1/auth/email/verify", json={"code": email_code("v@example.com")}, headers=h)
    assert r.status_code == 200 and r.json()["email_verified"]
    assert client.get("/v1/dashboard", headers=h).status_code == 200
    assert any(e["subject"] == "PaySplit: Welcome to PaySplit" for e in emails)


def test_profile_setup_validates_phone_for_the_country(client):
    h = signup(client, "p@example.com", profile=False)
    r = client.patch("/v1/me", json={"phone": "08031234567"}, headers=h)
    assert r.json()["error"]["code"] == "country_required"
    r = client.patch("/v1/me", json={"country": "NG", "phone": "0803123"}, headers=h)
    assert r.json()["error"]["code"] == "invalid_phone"
    assert client.patch("/v1/me", json={"country": "ZZ", "phone": "1"}, headers=h).json()["error"]["code"] == \
        "unsupported_country"
    r = client.patch("/v1/me", json={"country": "ng", "phone": "0803 123 4567"}, headers=h)
    assert (r.json()["country"], r.json()["phone"]) == ("NG", "+2348031234567")
    # KYC needs the profile; the profile country picks the flow
    h2 = signup(client, "q@example.com", profile=False)
    r = client.post("/v1/kyc/identity", json={"id_type": "bvn", "id_number": "22222222222"}, headers=h2)
    assert r.json()["error"]["code"] == "profile_incomplete"


def test_countries_and_regional_identity_rules(client):
    countries = {c["code"]: c for c in client.get("/v1/countries").json()}
    assert [d["id_type"] for d in countries["NG"]["id_documents"]] == ["bvn", "nin"]
    assert countries["NG"]["verification_available"] and not countries["GB"]["verification_available"]
    assert "residential_address" in countries["GB"]["extra_fields"]

    h = signup(client, "gb@example.com", profile=False)
    client.patch("/v1/me", json={"country": "GB", "phone": "07700900123"}, headers=h)
    assert client.get("/v1/kyc/status", headers=h).json()["status"] == "not_started"
    r = client.post("/v1/kyc/identity", json={"id_type": "bvn", "id_number": "22222222222"}, headers=h)
    assert r.json()["error"]["code"] == "invalid_id_type"
    r = client.post("/v1/kyc/identity", json={"id_type": "passport", "id_number": "123456789"}, headers=h)
    assert r.json()["error"]["code"] == "unsupported_region"

    h = signup(client, "ng@example.com")
    r = client.post("/v1/kyc/identity", json={"id_type": "nin", "id_number": "1234567"}, headers=h)
    assert r.json()["error"]["code"] == "invalid_id_number"


def test_overall_kyc_status_and_onboarding_progress(client, hepaid):
    h = signup(client, "s@example.com")
    s = client.get("/v1/kyc/status", headers=h).json()
    assert s["status"] == "not_started" and "BVN or NIN" in s["next_step"]
    h = verified_user(client, "t@example.com", liveness=False)
    s = client.get("/v1/kyc/status", headers=h).json()
    assert s["status"] == "approved" and s["liveness_status"] == "pending"  # liveness is optional in Nigeria
    ob = client.get("/v1/onboarding", headers=h).json()
    done = {s["key"] for s in ob["steps"] if s["status"] == "done"}
    assert {"email", "profile", "identity", "salary_account"} <= done and ob["can_transact"]
    assert ob["next_step"]["key"] == "salary_date" and ob["restricted_until_verified"] == []
    # name and country are locked after verification
    assert client.patch("/v1/me", json={"country": "GH"}, headers=h).json()["error"]["code"] == "country_locked"
    assert client.patch("/v1/me", json={"first_name": "Other"}, headers=h).json()["error"]["code"] == "name_locked"
