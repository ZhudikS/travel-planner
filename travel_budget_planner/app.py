from __future__ import annotations

import csv
import hmac
import io
import os
import secrets
import sqlite3
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from flask import (
    Flask, abort, flash, g, make_response, redirect, render_template,
    request, session, url_for,
)

BASE_DIR = Path(__file__).resolve().parent
CATEGORIES = ("Транспорт", "Жильё", "Питание", "Досуг", "Прочее")


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATABASE=os.environ.get("DATABASE_PATH") or str(Path(app.instance_path) / "travel_budget.sqlite3"),
        TESTING=False,
    )
    if test_config:
        app.config.update(test_config)

    app.jinja_env.filters["money"] = format_money
    app.jinja_env.globals["categories"] = CATEGORIES

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            db = sqlite3.connect(app.config["DATABASE"])
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            g.db = db
        return g.db

    @app.teardown_appcontext
    def close_db(_error: BaseException | None = None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def init_db() -> None:
        schema = (BASE_DIR / "schema.sql").read_text(encoding="utf-8")
        get_db().executescript(schema)
        get_db().commit()

    with app.app_context():
        init_db()

    @app.before_request
    def protect_posts() -> None:
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            supplied = request.form.get("csrf_token", "")
            expected = session.get("csrf_token", "")
            if not supplied or not hmac.compare_digest(supplied, expected):
                abort(400, description="Срок действия формы истёк. Обновите страницу и повторите действие.")

    @app.context_processor
    def inject_template_values() -> dict[str, Any]:
        return {"csrf_token": session.get("csrf_token", ""),
                "form_errors": session.pop("form_errors", {})}

    @app.errorhandler(400)
    def bad_request(error: Any):
        return render_template("error.html", code=400, message=getattr(error, "description", "Некорректный запрос.")), 400

    @app.errorhandler(404)
    def not_found(_error: Any):
        return render_template("error.html", code=404, message="Запрашиваемая запись не найдена."), 404

    def db() -> sqlite3.Connection:
        return get_db()

    def redirect_with_errors(endpoint: str, errors: dict[str, str], **values: Any):
        session["form_errors"] = errors
        return redirect(url_for(endpoint, **values))

    def parse_iso_date(value: str, field_name: str) -> date:
        try:
            parsed = date.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValueError(f"Поле «{field_name}»: укажите корректную дату.")
        if parsed.isoformat() != value:
            raise ValueError(f"Поле «{field_name}»: используйте формат ГГГГ-ММ-ДД.")
        return parsed

    def parse_money(value: str, field_name: str, *, allow_zero: bool = False) -> int:
        normalized = (value or "").strip().replace(" ", "").replace(",", ".")
        try:
            amount = Decimal(normalized)
        except (InvalidOperation, ValueError):
            raise ValueError(f"Поле «{field_name}»: введите сумму, например 1250,50.")
        if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
            qualifier = "неотрицательной" if allow_zero else "положительной"
            raise ValueError(f"Поле «{field_name}»: сумма должна быть {qualifier}.")
        if amount.as_tuple().exponent < -2:
            raise ValueError(f"Поле «{field_name}»: допускается не более двух знаков после запятой.")
        cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if cents > 9_000_000_000_000:
            raise ValueError(f"Поле «{field_name}»: сумма слишком велика.")
        return cents

    def require_category(value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError("Выберите категорию из списка.")
        return value

    def fetch_trip(trip_id: int) -> sqlite3.Row:
        trip = db().execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if trip is None:
            abort(404)
        return trip

    def trip_payload(trip_id: int, expense_from: str = "", expense_to: str = "") -> dict[str, Any]:
        trip = fetch_trip(trip_id)
        trip_start = date.fromisoformat(trip["start_date"])
        trip_end = date.fromisoformat(trip["end_date"])
        day_count = (trip_end - trip_start).days + 1

        plan_rows = db().execute(
            "SELECT category, COALESCE(SUM(amount_cents), 0) AS planned "
            "FROM budget_items WHERE trip_id = ? GROUP BY category", (trip_id,)
        ).fetchall()
        actual_rows = db().execute(
            "SELECT category, COALESCE(SUM(amount_cents), 0) AS actual "
            "FROM expenses WHERE trip_id = ? GROUP BY category", (trip_id,)
        ).fetchall()
        planned_by_category = {row["category"]: row["planned"] for row in plan_rows}
        actual_by_category = {row["category"]: row["actual"] for row in actual_rows}
        category_stats = []
        unplanned_total = 0
        for category in CATEGORIES:
            planned = int(planned_by_category.get(category, 0))
            actual = int(actual_by_category.get(category, 0))
            if planned == 0:
                unplanned_total += actual
            category_stats.append({
                "category": category,
                "planned": planned,
                "actual": actual,
                "variance": actual - planned,
                "has_plan": planned > 0,
            })

        totals = db().execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS spent, COUNT(*) AS expense_count "
            "FROM expenses WHERE trip_id = ?", (trip_id,)
        ).fetchone()
        spent = int(totals["spent"])
        budget = int(trip["budget_cents"])
        plan_total = sum(int(row["planned"]) for row in plan_rows)
        average = int((Decimal(spent) / Decimal(day_count)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        daily_totals = {
            row["spent_on"]: int(row["total"])
            for row in db().execute(
                "SELECT spent_on, SUM(amount_cents) AS total FROM expenses "
                "WHERE trip_id = ? GROUP BY spent_on", (trip_id,)
            ).fetchall()
        }
        daily = []
        current_day = trip_start
        max_daily = max(daily_totals.values(), default=0)
        while current_day <= trip_end:
            amount = daily_totals.get(current_day.isoformat(), 0)
            daily.append({
                "date": current_day.isoformat(),
                "amount": amount,
                "bar_width": round(amount / max_daily * 100) if max_daily else 0,
            })
            current_day += timedelta(days=1)

        budget_items = db().execute(
            "SELECT * FROM budget_items WHERE trip_id = ? ORDER BY id DESC", (trip_id,)
        ).fetchall()
        itinerary = db().execute(
            "SELECT * FROM itinerary_items WHERE trip_id = ? ORDER BY event_date, id", (trip_id,)
        ).fetchall()

        filters: list[Any] = [trip_id]
        where = "trip_id = ?"
        if expense_from:
            where += " AND spent_on >= ?"
            filters.append(expense_from)
        if expense_to:
            where += " AND spent_on <= ?"
            filters.append(expense_to)
        expenses = db().execute(
            f"SELECT * FROM expenses WHERE {where} ORDER BY spent_on DESC, id DESC", filters
        ).fetchall()
        return {
            "trip": trip,
            "day_count": day_count,
            "spent": spent,
            "remaining": budget - spent,
            "average": average,
            "plan_total": plan_total,
            "plan_over_limit": plan_total > budget,
            "unplanned_total": unplanned_total,
            "category_stats": category_stats,
            "budget_items": budget_items,
            "daily": daily,
            "itinerary": itinerary,
            "expenses": expenses,
            "expense_from": expense_from,
            "expense_to": expense_to,
            "expense_count": int(totals["expense_count"]),
        }

    @app.get("/")
    def index():
        trips = db().execute(
            "SELECT t.*, COALESCE((SELECT SUM(e.amount_cents) FROM expenses e WHERE e.trip_id=t.id), 0) AS spent "
            "FROM trips t ORDER BY t.start_date DESC, t.id DESC"
        ).fetchall()
        return render_template("index.html", trips=trips)

    @app.post("/trips")
    def create_trip():
        errors: dict[str, str] = {}
        title = request.form.get("title", "").strip()
        destination = request.form.get("destination", "").strip()
        start_raw = request.form.get("start_date", "")
        end_raw = request.form.get("end_date", "")
        if not title:
            errors["title"] = "Введите название поездки."
        elif len(title) > 120:
            errors["title"] = "Название не должно превышать 120 символов."
        if not destination:
            errors["destination"] = "Укажите место поездки."
        elif len(destination) > 160:
            errors["destination"] = "Место не должно превышать 160 символов."
        try:
            start = parse_iso_date(start_raw, "Начало поездки")
        except ValueError as exc:
            errors["start_date"] = str(exc)
            start = None
        try:
            end = parse_iso_date(end_raw, "Окончание поездки")
        except ValueError as exc:
            errors["end_date"] = str(exc)
            end = None
        if start and end and end < start:
            errors["end_date"] = "Дата окончания не может быть раньше даты начала."
        try:
            budget = parse_money(request.form.get("budget", ""), "Общий лимит", allow_zero=True)
        except ValueError as exc:
            errors["budget"] = str(exc)
            budget = 0
        if errors:
            return redirect_with_errors("index", errors)
        db().execute(
            "INSERT INTO trips(title, destination, start_date, end_date, budget_cents) VALUES (?, ?, ?, ?, ?)",
            (title, destination, start.isoformat(), end.isoformat(), budget),
        )
        db().commit()
        flash("Поездка создана. Теперь заполните бюджет и план по дням.", "success")
        new_id = db().execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        return redirect(url_for("trip_detail", trip_id=new_id))

    @app.get("/trips/<int:trip_id>")
    def trip_detail(trip_id: int):
        date_from = request.args.get("from", "").strip()
        date_to = request.args.get("to", "").strip()
        try:
            if date_from:
                parse_iso_date(date_from, "Дата с")
            if date_to:
                parse_iso_date(date_to, "Дата по")
            if date_from and date_to and date_from > date_to:
                raise ValueError("Начальная дата фильтра не может быть позже конечной.")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("trip_detail", trip_id=trip_id))
        payload = trip_payload(trip_id, date_from, date_to)
        return render_template("trip_detail.html", **payload)

    @app.post("/trips/<int:trip_id>/budget-items")
    def add_budget_item(trip_id: int):
        fetch_trip(trip_id)
        errors: dict[str, str] = {}
        try:
            category = require_category(request.form.get("category", ""))
        except ValueError as exc:
            errors["budget_category"] = str(exc)
            category = ""
        try:
            amount = parse_money(request.form.get("amount", ""), "Плановая сумма", allow_zero=True)
        except ValueError as exc:
            errors["budget_amount"] = str(exc)
            amount = 0
        if errors:
            return redirect_with_errors("trip_detail", errors, trip_id=trip_id)
        db().execute(
            "INSERT INTO budget_items(trip_id, category, amount_cents) VALUES (?, ?, ?)",
            (trip_id, category, amount),
        )
        db().commit()
        flash("Плановая статья добавлена.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.post("/trips/<int:trip_id>/expenses")
    def add_expense(trip_id: int):
        trip = fetch_trip(trip_id)
        errors: dict[str, str] = {}
        raw_date = request.form.get("spent_on", "")
        try:
            spent_on = parse_iso_date(raw_date, "Дата расхода")
            if not (date.fromisoformat(trip["start_date"]) <= spent_on <= date.fromisoformat(trip["end_date"])):
                errors["spent_on"] = "Дата расхода должна попадать в даты поездки."
        except ValueError as exc:
            errors["spent_on"] = str(exc)
            spent_on = None
        try:
            category = require_category(request.form.get("category", ""))
        except ValueError as exc:
            errors["expense_category"] = str(exc)
            category = ""
        try:
            amount = parse_money(request.form.get("amount", ""), "Сумма расхода")
        except ValueError as exc:
            errors["expense_amount"] = str(exc)
            amount = 0
        comment = request.form.get("comment", "").strip()
        if len(comment) > 500:
            errors["expense_comment"] = "Комментарий не должен превышать 500 символов."
        if errors:
            return redirect_with_errors("trip_detail", errors, trip_id=trip_id)
        db().execute(
            "INSERT INTO expenses(trip_id, spent_on, category, amount_cents, comment) VALUES (?, ?, ?, ?, ?)",
            (trip_id, spent_on.isoformat(), category, amount, comment),
        )
        db().commit()
        flash("Расход сохранён.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.post("/trips/<int:trip_id>/itinerary")
    def add_itinerary(trip_id: int):
        trip = fetch_trip(trip_id)
        errors: dict[str, str] = {}
        try:
            event_date = parse_iso_date(request.form.get("event_date", ""), "Дата пункта маршрута")
            if not (date.fromisoformat(trip["start_date"]) <= event_date <= date.fromisoformat(trip["end_date"])):
                errors["event_date"] = "Дата пункта маршрута должна попадать в даты поездки."
        except ValueError as exc:
            errors["event_date"] = str(exc)
            event_date = None
        place = request.form.get("place", "").strip()
        note = request.form.get("note", "").strip()
        if not place:
            errors["place"] = "Укажите место."
        elif len(place) > 180:
            errors["place"] = "Название места не должно превышать 180 символов."
        if len(note) > 500:
            errors["note"] = "Заметка не должна превышать 500 символов."
        if errors:
            return redirect_with_errors("trip_detail", errors, trip_id=trip_id)
        db().execute(
            "INSERT INTO itinerary_items(trip_id, event_date, place, note) VALUES (?, ?, ?, ?)",
            (trip_id, event_date.isoformat(), place, note),
        )
        db().commit()
        flash("Пункт маршрута добавлен.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.post("/trips/<int:trip_id>/delete")
    def delete_trip(trip_id: int):
        fetch_trip(trip_id)
        db().execute("DELETE FROM trips WHERE id = ?", (trip_id,))
        db().commit()
        flash("Поездка и связанные записи удалены.", "success")
        return redirect(url_for("index"))

    @app.post("/trips/<int:trip_id>/budget-items/<int:item_id>/delete")
    def delete_budget_item(trip_id: int, item_id: int):
        fetch_trip(trip_id)
        db().execute("DELETE FROM budget_items WHERE id = ? AND trip_id = ?", (item_id, trip_id))
        db().commit()
        flash("Плановая статья удалена.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.post("/trips/<int:trip_id>/expenses/<int:expense_id>/delete")
    def delete_expense(trip_id: int, expense_id: int):
        fetch_trip(trip_id)
        db().execute("DELETE FROM expenses WHERE id = ? AND trip_id = ?", (expense_id, trip_id))
        db().commit()
        flash("Расход удалён.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.post("/trips/<int:trip_id>/itinerary/<int:item_id>/delete")
    def delete_itinerary_item(trip_id: int, item_id: int):
        fetch_trip(trip_id)
        db().execute("DELETE FROM itinerary_items WHERE id = ? AND trip_id = ?", (item_id, trip_id))
        db().commit()
        flash("Пункт маршрута удалён.", "success")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    @app.get("/trips/<int:trip_id>/export/budget.csv")
    def export_budget(trip_id: int):
        trip = fetch_trip(trip_id)
        rows = db().execute(
            "SELECT category, SUM(amount_cents) AS amount FROM budget_items WHERE trip_id = ? "
            "GROUP BY category ORDER BY category", (trip_id,)
        ).fetchall()
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["Поездка", "Категория", "Плановая сумма, RUB"])
        for row in rows:
            writer.writerow([csv_safe(trip["title"]), csv_safe(row["category"]), cents_to_decimal(row["amount"])])
        return csv_response(buffer.getvalue(), f"trip_{trip_id}_budget.csv")

    @app.get("/trips/<int:trip_id>/export/expenses.csv")
    def export_expenses(trip_id: int):
        trip = fetch_trip(trip_id)
        date_from = request.args.get("from", "").strip()
        date_to = request.args.get("to", "").strip()
        filters: list[Any] = [trip_id]
        where = "trip_id = ?"
        try:
            if date_from:
                parse_iso_date(date_from, "Дата с")
                where += " AND spent_on >= ?"
                filters.append(date_from)
            if date_to:
                parse_iso_date(date_to, "Дата по")
                where += " AND spent_on <= ?"
                filters.append(date_to)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("trip_detail", trip_id=trip_id))
        if date_from and date_to and date_from > date_to:
            flash("Начальная дата фильтра не может быть позже конечной.", "error")
            return redirect(url_for("trip_detail", trip_id=trip_id))
        rows = db().execute(
            f"SELECT spent_on, category, amount_cents, comment FROM expenses WHERE {where} ORDER BY spent_on, id",
            filters,
        ).fetchall()
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(["Поездка", "Дата", "Категория", "Сумма, RUB", "Комментарий"])
        for row in rows:
            writer.writerow([
                csv_safe(trip["title"]), row["spent_on"], csv_safe(row["category"]),
                cents_to_decimal(row["amount_cents"]), csv_safe(row["comment"]),
            ])
        suffix = "_expenses" + (f"_{date_from}" if date_from else "") + (f"_{date_to}" if date_to else "") + ".csv"
        return csv_response(buffer.getvalue(), f"trip_{trip_id}{suffix}")

    return app


def csv_safe(value: Any) -> str:
    """Keep user-controlled CSV text from being interpreted as a spreadsheet formula."""
    text = "" if value is None else str(value)
    # Spreadsheet applications may ignore leading whitespace before formula markers.
    first_meaningful = text.lstrip(" \t\r\n\v\f")
    if first_meaningful.startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def cents_to_decimal(cents: int) -> str:
    value = Decimal(int(cents)) / Decimal(100)
    return f"{value:.2f}"


def format_money(cents: int | None) -> str:
    amount = Decimal(int(cents or 0)) / Decimal(100)
    whole, fractional = f"{amount:.2f}".split(".")
    whole_grouped = f"{int(whole):,}".replace(",", " ")
    return f"{whole_grouped},{fractional} ₽"


def csv_response(content: str, filename: str):
    # UTF-8 with BOM is still UTF-8 and opens correctly in common spreadsheet editors.
    response = make_response("\ufeff" + content)
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def seed_demo_data(app: Flask) -> tuple[int, int]:
    """Insert the two specification demo trips once; never removes user records."""
    with app.app_context():
        connection = sqlite3.connect(app.config["DATABASE"])
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        cur = connection.cursor()
        trip_specs = [
            ("Петербург: культурный маршрут", "Санкт-Петербург", "2026-07-01", "2026-07-05", 5_000_000, "demo_spb_2026"),
            ("Казань: выходные", "Казань", "2026-09-10", "2026-09-12", 2_500_000, "demo_kazan_2026"),
        ]
        ids: dict[str, int] = {}
        for title, destination, start, end, budget, key in trip_specs:
            existing = cur.execute("SELECT id FROM trips WHERE demo_key = ?", (key,)).fetchone()
            if existing:
                ids[key] = int(existing["id"])
                continue
            cur.execute(
                "INSERT INTO trips(title, destination, start_date, end_date, budget_cents, demo_key) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (title, destination, start, end, budget, key),
            )
            ids[key] = int(cur.lastrowid)

        spb_id = ids["demo_spb_2026"]
        kazan_id = ids["demo_kazan_2026"]
        # Unique demo_key on the trip is the idempotency marker for all its sample children.
        if cur.execute("SELECT COUNT(*) FROM budget_items WHERE trip_id = ?", (spb_id,)).fetchone()[0] == 0:
            plans = [("Транспорт", 600_000), ("Жильё", 2_000_000), ("Питание", 700_000),
                     ("Досуг", 600_000), ("Прочее", 300_000)]
            cur.executemany("INSERT INTO budget_items(trip_id, category, amount_cents) VALUES (?, ?, ?)",
                            [(spb_id, category, amount) for category, amount in plans])
            expenses = [
                ("2026-07-01", "Транспорт", 300_000, "Проезд до города"),
                ("2026-07-05", "Транспорт", 100_000, "Городской транспорт"),
                ("2026-07-03", "Транспорт", 100_000, "Такси"),
                ("2026-07-01", "Жильё", 1_200_000, "Проживание, первая часть"),
                ("2026-07-03", "Жильё", 1_100_000, "Проживание, вторая часть"),
                ("2026-07-01", "Питание", 90_000, "Завтрак"),
                ("2026-07-02", "Питание", 110_000, "Обед"),
                ("2026-07-03", "Питание", 100_000, "Ужин"),
                ("2026-07-04", "Питание", 100_000, "Кафе"),
                ("2026-07-02", "Досуг", 80_000, "Музей"),
                ("2026-07-03", "Досуг", 70_000, "Экскурсия"),
                ("2026-07-04", "Досуг", 50_000, "Выставка"),
                ("2026-07-01", "Прочее", 30_000, "Сувениры"),
                ("2026-07-04", "Прочее", 30_000, "Камера хранения"),
                ("2026-07-05", "Прочее", 40_000, "Непредвиденные расходы"),
            ]
            cur.executemany(
                "INSERT INTO expenses(trip_id, spent_on, category, amount_cents, comment) VALUES (?, ?, ?, ?, ?)",
                [(spb_id, *row) for row in expenses],
            )
            route = [
                ("2026-07-01", "Дворцовая площадь", "Прогулка по историческому центру"),
                ("2026-07-02", "Эрмитаж", "Посещение основной экспозиции"),
                ("2026-07-03", "Петропавловская крепость", "Осмотр территории и музея"),
                ("2026-07-04", "Петергоф", "Прогулка по парку"),
                ("2026-07-05", "Невский проспект", "Свободное время перед отъездом"),
            ]
            cur.executemany(
                "INSERT INTO itinerary_items(trip_id, event_date, place, note) VALUES (?, ?, ?, ?)",
                [(spb_id, *row) for row in route],
            )
        if cur.execute("SELECT COUNT(*) FROM budget_items WHERE trip_id = ?", (kazan_id,)).fetchone()[0] == 0:
            plans2 = [("Транспорт", 400_000), ("Жильё", 1_000_000), ("Питание", 500_000),
                      ("Досуг", 400_000), ("Прочее", 200_000)]
            cur.executemany("INSERT INTO budget_items(trip_id, category, amount_cents) VALUES (?, ?, ?)",
                            [(kazan_id, category, amount) for category, amount in plans2])
        connection.commit()
        connection.close()
        return spb_id, kazan_id


app = create_app()

if __name__ == "__main__":
    # Local-only MVP: deliberately do not bind to a public interface.
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
