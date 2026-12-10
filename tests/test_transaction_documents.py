from app.engine import receive_salary
from tests.test_api import N, auth, make_user


FROM = "2026-01-01"
TO = "2026-12-31"


def test_statement_downloads_require_authentication(client):
    assert client.get(f"/transactions/statement.csv?date_from={FROM}&date_to={TO}").status_code == 401
    assert client.get(f"/transactions/statement.pdf?date_from={FROM}&date_to={TO}").status_code == 401


def test_csv_statement_download(client, db):
    user = make_user(db)
    receive_salary(db, user=user, amount_kobo=N(1250), provider_reference="statement-csv-event")
    db.commit()

    response = client.get(
        f"/transactions/statement.csv?date_from={FROM}&date_to={TO}", headers=auth(user),
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment; filename=\"paysplit-statement-" in response.headers["content-disposition"]
    assert "payin:statement-csv-event" in response.text
    assert "1250.00" in response.text
    assert response.headers["cache-control"] == "no-store"


def test_pdf_statement_download(client, db):
    user = make_user(db)
    receive_salary(db, user=user, amount_kobo=N(2500), provider_reference="statement-pdf-event")
    db.commit()

    response = client.get(
        f"/transactions/statement.pdf?date_from={FROM}&date_to={TO}", headers=auth(user),
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert "paysplit-statement-" in response.headers["content-disposition"]


def test_receipt_download_is_owner_scoped(client, db):
    owner = make_user(db, "receipt-owner@test.com")
    other = make_user(db, "receipt-other@test.com")
    receive_salary(db, user=owner, amount_kobo=N(3000), provider_reference="receipt-owner-event")
    db.commit()
    reference = "payin:receipt-owner-event"

    response = client.get(f"/transactions/{reference}/receipt.pdf", headers=auth(owner))
    denied = client.get(f"/transactions/{reference}/receipt.pdf", headers=auth(other))

    assert response.status_code == 200
    assert response.content.startswith(b"%PDF")
    assert response.headers["content-type"] == "application/pdf"
    assert denied.status_code == 404


def test_receipt_download_returns_404_for_unknown_reference(client, db):
    user = make_user(db)
    response = client.get("/transactions/not-a-real-reference/receipt.pdf", headers=auth(user))
    assert response.status_code == 404


def test_statement_period_validation(client, db):
    user = make_user(db)
    headers = auth(user)

    reversed_dates = client.get(
        "/transactions/statement.csv?date_from=2026-12-31&date_to=2026-01-01", headers=headers,
    )
    too_long = client.get(
        "/transactions/statement.pdf?date_from=2025-01-01&date_to=2026-01-02", headers=headers,
    )
    missing_date = client.get("/transactions/statement.csv?date_from=2026-01-01", headers=headers)

    assert reversed_dates.status_code == 422
    assert too_long.status_code == 422
    assert missing_date.status_code == 422


def test_statement_allows_exactly_366_calendar_days(client, db):
    user = make_user(db)
    response = client.get(
        "/transactions/statement.csv?date_from=2024-01-01&date_to=2024-12-31",
        headers=auth(user),
    )
    assert response.status_code == 200
