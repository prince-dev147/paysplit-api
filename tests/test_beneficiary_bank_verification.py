from tests.test_api import auth, make_user


def test_banks_endpoint_requires_authentication(client):
    response = client.get("/beneficiaries/banks")
    assert response.status_code == 401


def test_banks_endpoint_returns_provider_bank_list(client, db):
    headers = auth(make_user(db))
    response = client.get("/beneficiaries/banks", headers=headers)
    assert response.status_code == 200
    assert {"code": "058", "name": "Test Bank"} in response.json()


def test_account_resolution_returns_provider_verified_name(client, db):
    headers = auth(make_user(db))
    response = client.post(
        "/beneficiaries/resolve-account",
        json={"bank_code": "058", "account_number": "0123456789"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json() == {
        "bank_code": "058",
        "bank_name": "Test Bank",
        "account_number_masked": "******6789",
        "account_name": "VERIFIED ACCOUNT NAME",
    }


def test_invalid_bank_is_rejected(client, db):
    headers = auth(make_user(db))
    response = client.post(
        "/beneficiaries/resolve-account",
        json={"bank_code": "999", "account_number": "0123456789"},
        headers=headers,
    )
    assert response.status_code == 422


def test_beneficiary_creation_ignores_forged_bank_and_account_names(client, db):
    headers = auth(make_user(db))
    response = client.post(
        "/beneficiaries",
        json={
            "name": "Rent",
            "category": "Rent",
            "bank_name": "Fake Bank Supplied By Client",
            "bank_code": "058",
            "account_number": "1122334455",
            "account_name": "FAKE ACCOUNT NAME",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["bank_name"] == "Test Bank"
    assert response.json()["account_name"] == "VERIFIED ACCOUNT NAME"


def test_account_resolution_rejects_unresolved_account(client, db):
    headers = auth(make_user(db))
    response = client.post(
        "/beneficiaries/resolve-account",
        json={"bank_code": "058", "account_number": "1234560000"},
        headers=headers,
    )
    assert response.status_code == 422
