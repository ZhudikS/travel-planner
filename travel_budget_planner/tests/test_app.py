import sqlite3

import pytest

from app import create_app, seed_demo_data, csv_safe


@pytest.fixture
def app(tmp_path):
    database = tmp_path / "test.sqlite3"
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-key",
        "DATABASE": str(database),
    })


@pytest.fixture
def client(app):
    return app.test_client()


def csrf(client):
    client.get("/")
    with client.session_transaction() as session:
        return session["csrf_token"]


def create_trip(client, *, start="2026-01-01", end="2026-01-05", budget="50000.00"):
    token = csrf(client)
    response = client.post("/trips", data={
        "csrf_token": token,
        "title": "Проверочная поездка",
        "destination": "Казань",
        "start_date": start,
        "end_date": end,
        "budget": budget,
    }, follow_redirects=True)
    assert response.status_code == 200
    return response


def trip_id(app):
    with app.app_context():
        # Read through SQLite directly to avoid depending on a template implementation.
        con = sqlite3.connect(app.config["DATABASE"])
        row = con.execute("SELECT id FROM trips ORDER BY id DESC LIMIT 1").fetchone()
        con.close()
        return row[0]


def test_acceptance_remaining_and_average(client, app):
    create_trip(client)
    tid = trip_id(app)
    client.post(f"/trips/{tid}/expenses", data={
        "csrf_token": csrf(client), "spent_on": "2026-01-03", "category": "Питание",
        "amount": "35000.00", "comment": "Общие расходы",
    })
    page = client.get(f"/trips/{tid}")
    assert page.status_code == 200
    assert "15 000,00 ₽" in page.get_data(as_text=True)
    assert "7 000,00 ₽" in page.get_data(as_text=True)


def test_housing_variance_is_3000(client, app):
    create_trip(client)
    tid = trip_id(app)
    client.post(f"/trips/{tid}/budget-items", data={
        "csrf_token": csrf(client), "category": "Жильё", "amount": "20000.00",
    })
    client.post(f"/trips/{tid}/expenses", data={
        "csrf_token": csrf(client), "spent_on": "2026-01-02", "category": "Жильё",
        "amount": "23000.00", "comment": "Отель",
    })
    page = client.get(f"/trips/{tid}")
    assert "+3 000,00 ₽" in page.get_data(as_text=True)


def test_out_of_trip_expense_is_rejected(client, app):
    create_trip(client)
    tid = trip_id(app)
    client.post(f"/trips/{tid}/expenses", data={
        "csrf_token": csrf(client), "spent_on": "2026-01-06", "category": "Питание",
        "amount": "100.00", "comment": "За пределами поездки",
    }, follow_redirects=True)
    page = client.get(f"/trips/{tid}")
    assert "Дата расхода должна попадать в даты поездки." in page.get_data(as_text=True)
    with app.app_context():
        con = sqlite3.connect(app.config["DATABASE"])
        count = con.execute("SELECT COUNT(*) FROM expenses WHERE trip_id = ?", (tid,)).fetchone()[0]
        con.close()
    assert count == 0


def test_out_of_trip_itinerary_is_rejected(client, app):
    create_trip(client)
    tid = trip_id(app)
    client.post(f"/trips/{tid}/itinerary", data={
        "csrf_token": csrf(client), "event_date": "2025-12-31", "place": "Место вне поездки",
        "note": "Неверная дата",
    })
    with app.app_context():
        con = sqlite3.connect(app.config["DATABASE"])
        count = con.execute("SELECT COUNT(*) FROM itinerary_items WHERE trip_id = ?", (tid,)).fetchone()[0]
        con.close()
    assert count == 0


def test_data_survives_app_recreation(tmp_path, client):
    database = tmp_path / "persistent.sqlite3"
    app1 = create_app({"TESTING": True, "SECRET_KEY": "same-secret", "DATABASE": str(database)})
    first_client = app1.test_client()
    create_trip(first_client)
    tid = trip_id(app1)

    app2 = create_app({"TESTING": True, "SECRET_KEY": "same-secret", "DATABASE": str(database)})
    second_client = app2.test_client()
    response = second_client.get(f"/trips/{tid}")
    assert response.status_code == 200
    assert "Проверочная поездка" in response.get_data(as_text=True)


def test_seed_is_idempotent_and_matches_demo_counts(app):
    first_ids = seed_demo_data(app)
    second_ids = seed_demo_data(app)
    assert first_ids == second_ids
    with app.app_context():
        con = sqlite3.connect(app.config["DATABASE"])
        assert con.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 15
        assert con.execute("SELECT COUNT(*) FROM itinerary_items").fetchone()[0] == 5
        con.close()


@pytest.mark.parametrize("value", [
    "=SUM(1,1)", "  =1+1", "\t@command", "+1+1", "-1+1", "@SUM(A1:A2)",
])
def test_csv_formula_text_is_escaped(value):
    assert csv_safe(value).startswith("'")


def test_csrf_is_required(client):
    response = client.post("/trips", data={"title": "Без токена"})
    assert response.status_code == 400
