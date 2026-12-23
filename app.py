import calendar
import csv
import io
import math
import os
import re
import secrets
import smtplib
import threading
import time as time_module
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from functools import wraps
from zoneinfo import ZoneInfo

import stripe
from flask import Flask, Response, flash, jsonify, redirect, render_template, request, session, url_for
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

DEBUG_MODE = os.environ.get("FLASK_DEBUG", "1") == "1"

app = Flask(__name__)
_secret_key = os.environ.get("SECRET_KEY", "").strip()
if not _secret_key:
    if DEBUG_MODE:
        _secret_key = "dev-tylko-lokalnie-nie-uzywaj-na-serwerze"
    else:
        raise RuntimeError(
            "Brak zmiennej środowiskowej SECRET_KEY w trybie produkcyjnym!"
        )

app.config["SECRET_KEY"] = _secret_key
app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
    "DATABASE_URL", "sqlite:///zajazd_obiady.db"
)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = not DEBUG_MODE
app.config["WTF_CSRF_TIME_LIMIT"] = 60 * 60 * 8  # 8 godzin

csrf = CSRFProtect(app)

# --- KONFIGURACJA POCZTY GMAIL DO WYSYŁKI MAILI ---
# np. "zajazd.obiady@gmail.com"
GMAIL_SENDER = os.environ.get("GMAIL_SENDER", "")
GMAIL_APP_PASSWORD = os.environ.get(
    "GMAIL_APP_PASSWORD", "")  # np. "abcd efgh ijkl mnop"

# --- KONFIGURACJA BRAMKI PŁATNICZEJ STRIPE (BLIK / P24 / KARTY) ---
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
APP_BASE_URL = os.environ.get("APP_BASE_URL", "http://127.0.0.1:5000")
CRON_SECRET = os.environ.get("CRON_SECRET", "").strip()

if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

db = SQLAlchemy(app)
TZ = ZoneInfo("Europe/Warsaw")

POLISH_MONTHS = [
    "", "Styczeń", "Luty", "Marzec", "Kwiecień", "Maj", "Czerwiec",
    "Lipiec", "Sierpień", "Wrzesień", "Październik", "Listopad", "Grudzień"
]

POLISH_WEEKDAYS = [
    "Poniedziałek", "Wtorek", "Środa", "Czwartek", "Piątek", "Sobota", "Niedziela"
]

MAX_PARENT_CHILD_EDITS = 2


# --- MODELE BAZY DANYCH ---

class School(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(140), unique=True, nullable=False)
    address = db.Column(db.String(200), default="", nullable=False)
    children = db.relationship("Child", backref="school", lazy=True)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    # 'RD' (rodzic) lub 'WFO' (administrator / firma obiadowa)
    role = db.Column(db.String(10), default="RD", nullable=False)
    is_verified = db.Column(db.Boolean, default=False, nullable=False)
    verification_code = db.Column(db.String(6), nullable=True)
    rodo_accepted_at = db.Column(db.DateTime, nullable=True)
    children = db.relationship("Child", backref="parent", lazy=True)


class Child(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    school_id = db.Column(db.Integer, db.ForeignKey(
        "school.id"), nullable=False)
    school_class = db.Column(db.String(40), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    edit_count = db.Column(db.Integer, default=0, nullable=False)
    parent_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    cancellations = db.relationship(
        "MealCancellation", backref="child", lazy=True)
    audit_logs = db.relationship("ChildAuditLog", backref="child", lazy=True)


class ChildAuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    child_id = db.Column(db.Integer, db.ForeignKey("child.id"), nullable=False)
    changed_by = db.Column(db.String(120), nullable=False)
    change_summary = db.Column(db.String(300), nullable=False)
    changed_at = db.Column(
        db.DateTime, default=datetime.utcnow, nullable=False)


class MealCancellation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    child_id = db.Column(db.Integer, db.ForeignKey("child.id"), nullable=False)
    meal_date = db.Column(db.Date, nullable=False)
    __table_args__ = (db.UniqueConstraint(
        "child_id", "meal_date", name="uq_child_date"),)


class SchoolHoliday(db.Model):
    """Wykluczenia: globalne (school_id=None), całej szkoły (school_class=None) lub wybranej klasy."""
    id = db.Column(db.Integer, primary_key=True)
    holiday_date = db.Column(db.Date, nullable=False)
    school_id = db.Column(
        db.Integer, db.ForeignKey("school.id"), nullable=True)
    school_class = db.Column(db.String(40), nullable=True)
    description = db.Column(
        db.String(120), default="Dzień wolny", nullable=False)
    created_by = db.Column(db.String(120), default="WFO", nullable=False)
    is_exception = db.Column(db.Boolean, default=False, nullable=False)
    school = db.relationship("School", lazy=True)


class MonthlyRate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    meal_price = db.Column(db.Float, nullable=False)
    __table_args__ = (db.UniqueConstraint("year", "month", name="uq_rate_ym"),)


class ParentMonthlyPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    paid_amount = db.Column(db.Float, default=0.0, nullable=False)
    __table_args__ = (db.UniqueConstraint(
        "parent_id", "year", "month", name="uq_pay_parent_ym"),)


class PaymentTransaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Float, nullable=False)
    external_id = db.Column(db.String(120), unique=True, nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)
    created_at = db.Column(
        db.DateTime, default=datetime.utcnow, nullable=False)


class PaymentReminderLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    sent_date = db.Column(db.Date, nullable=False)
    reminder_type = db.Column(db.String(30), nullable=False)
    parent = db.relationship("User", lazy=True)
    __table_args__ = (db.UniqueConstraint("parent_id", "year",
                      "month", "sent_date", name="uq_rem_parent_day"),)


class Setting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    default_meal_price = db.Column(db.Float, default=15.0, nullable=False)
    bank_account = db.Column(
        db.String(64), default="00 0000 0000 0000 0000 0000 0000", nullable=False)
    company_name = db.Column(
        db.String(120), default="Zajazd - Obiady Szkolne", nullable=False)


# --- FUNKCJE POMOCNICZE I NORMALIZACJA ---

@app.context_processor
def inject_current_user():
    uid = session.get("user_id")
    cur_user = db.session.get(User, uid) if uid else None
    return {"current_user": cur_user}


def safe_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


def safe_float(value, default: float | None = None) -> float | None:
    try:
        num = float(str(value).strip().replace(",", "."))
        if not math.isfinite(num):
            return default
        return round(num, 2)
    except (ValueError, TypeError):
        return default


def csv_safe(value: str) -> str:
    """Chroni plik CSV przed wstrzyknięciem formuł w arkuszach kalkulacyjnych."""
    text = str(value or "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def parse_date_arg(date_str: str | None, default_date: date) -> date:
    if date_str:
        try:
            return date.fromisoformat(date_str.strip())
        except ValueError:
            pass
    return default_date


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    if request.is_json or request.path.endswith("-ajax"):
        return jsonify({"ok": False, "error": "Sesja wygasła. Odśwież stronę (F5) i spróbuj ponownie."}), 400
    flash("Formularz wygasł ze względów bezpieczeństwa. Odśwież stronę i spróbuj ponownie.", "error")
    return redirect(request.referrer or url_for("index"))


def normalize_class(cls: str) -> str:
    """Ujednolica zapis klasy, np. 'kl. 5 c' / '5 c' / '5c' -> '5C'."""
    cleaned = " ".join((cls or "").strip().upper().split())
    for prefix in ("KLASA ", "KL. ", "KL "):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):].strip()
    if cleaned.startswith("KL."):
        cleaned = cleaned[3:].strip()
    if re.fullmatch(r"\d+\s+[A-ZĄĆĘŁŃÓŚŹŻ]+", cleaned):
        cleaned = "".join(cleaned.split())
    return cleaned


def class_sort_key(cls_name: str) -> tuple:
    m = re.match(r"^(\d+)(.*)$", cls_name)
    if m:
        return (0, int(m.group(1)), m.group(2))
    return (1, 0, cls_name)


def parse_class_list(checkbox_values: list[str], extra_text: str) -> list[str]:
    result = []
    seen = set()
    extras = re.split(r"[,;]+", extra_text or "")
    for raw in list(checkbox_values) + extras:
        norm = normalize_class(raw)
        if norm and len(norm) <= 20 and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def is_email_configured() -> bool:
    return bool(GMAIL_SENDER.strip() and GMAIL_APP_PASSWORD.strip())


def send_email(to_email: str, subject: str, body: str) -> bool:
    print(f"\n==================== E-MAIL ====================")
    print(f"DO:    {to_email}")
    print(f"TEMAT: {subject}")
    print(f"------------------------------------------------")
    print(body)
    print(f"================================================\n")

    if not is_email_configured():
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Zajazd — Obiady Szkolne <{GMAIL_SENDER.strip()}>"
    msg["To"] = to_email
    msg.set_content(body)

    try:
        clean_password = GMAIL_APP_PASSWORD.replace(" ", "").strip()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(GMAIL_SENDER.strip(), clean_password)
            smtp.send_message(msg)
        return True
    except Exception as exc:
        print(f"[BŁĄD WYSYŁKI GMAIL DO {to_email}]: {exc}")
        return False


def now_pl() -> datetime:
    return datetime.now(TZ)


def parse_ym(ym_str: str | None) -> tuple[int, int]:
    today = now_pl().date()
    if ym_str and len(ym_str) == 7 and "-" in ym_str:
        try:
            y, m = map(int, ym_str.split("-"))
            if 2020 <= y <= 2100 and 1 <= m <= 12:
                return y, m
        except ValueError:
            pass
    return today.year, today.month


def shift_ym(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, (total % 12) + 1


def format_ym(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def get_month_price(year: int, month: int) -> float:
    rate = MonthlyRate.query.filter_by(year=year, month=month).first()
    if rate:
        return rate.meal_price
    setting = Setting.query.first()
    return setting.default_meal_price if setting else 15.0


def build_holidays_lookup() -> tuple[dict[date, str], dict[int, dict[date, str]], dict[tuple[int, str], dict[date, str]]]:
    """Zwraca 3 słowniki dni wolnych: globalne, dla całej szkoły oraz dla konkretnej klasy w szkole."""
    global_holidays: dict[date, str] = {}
    school_holidays: dict[int, dict[date, str]] = {}
    class_holidays: dict[tuple[int, str], dict[date, str]] = {}

    for h in SchoolHoliday.query.all():
        label = f"{h.description} [WYJĄTEK WFO]" if h.is_exception else h.description
        if h.school_id is None:
            global_holidays[h.holiday_date] = label
        elif not h.school_class:
            school_holidays.setdefault(h.school_id, {})[h.holiday_date] = label
        else:
            norm_cls = normalize_class(h.school_class)
            class_holidays.setdefault((h.school_id, norm_cls), {})[
                h.holiday_date] = label

    return global_holidays, school_holidays, class_holidays


def get_holiday_desc_for_child(
    child: Child,
    d: date,
    global_holidays: dict[date, str],
    school_holidays: dict[int, dict[date, str]],
    class_holidays: dict[tuple[int, str], dict[date, str]],
) -> str | None:
    if d in global_holidays:
        return global_holidays[d]
    sch_desc = school_holidays.get(child.school_id, {}).get(d)
    if sch_desc is not None:
        return f"Szkoła: {sch_desc}"
    norm_cls = normalize_class(child.school_class)
    cls_desc = class_holidays.get((child.school_id, norm_cls), {}).get(d)
    if cls_desc is not None:
        return f"Kl. {norm_cls}: {cls_desc}"
    return None


def can_modify_meal(target_date: date) -> bool:
    deadline = datetime.combine(
        target_date - timedelta(days=1), time(22, 0), tzinfo=TZ)
    return now_pl() < deadline


def first_available_date(school_id: int | None = None, school_class: str | None = None) -> date:
    global_h, school_h, class_h = build_holidays_lookup()
    norm_cls = normalize_class(school_class or "")
    today = now_pl().date()
    candidate = today + timedelta(days=1)
    if not can_modify_meal(candidate):
        candidate = today + timedelta(days=2)
    while True:
        is_hol = (
            (candidate in global_h)
            or (school_id is not None and candidate in school_h.get(school_id, {}))
            or (school_id is not None and norm_cls and candidate in class_h.get((school_id, norm_cls), {}))
        )
        if candidate.weekday() < 5 and not is_hol:
            return candidate
        candidate += timedelta(days=1)


def add_holidays_bulk(
    d_from: date,
    d_to: date,
    school_id: int | None,
    target_classes: list[str] | None,
    description: str,
    created_by: str,
    allow_exceptions: bool,
) -> tuple[int, int, int]:
    """Dodaje wykluczenia dla zakresu dat. Zwraca (dodano, duplikaty, pominięte_po_terminie)."""
    added = 0
    skipped_dup = 0
    skipped_deadline = 0
    cur = d_from
    classes_iter: list[str | None] = target_classes if target_classes is not None else [
        None]

    while cur <= d_to:
        if cur.weekday() < 5:
            can_mod = can_modify_meal(cur)
            if not can_mod and not allow_exceptions:
                skipped_deadline += 1
            else:
                is_exc = not can_mod
                for cls in classes_iter:
                    exists = SchoolHoliday.query.filter_by(
                        holiday_date=cur,
                        school_id=school_id,
                        school_class=cls,
                    ).first()
                    if exists:
                        skipped_dup += 1
                        continue
                    db.session.add(SchoolHoliday(
                        holiday_date=cur,
                        school_id=school_id,
                        school_class=cls,
                        description=description,
                        created_by=created_by,
                        is_exception=is_exc,
                    ))
                    added += 1
        cur += timedelta(days=1)

    db.session.commit()
    return added, skipped_dup, skipped_deadline


def child_scheduled_on(
    child: Child,
    d: date,
    cancelled_dates: set[date],
    global_holidays: dict[date, str],
    school_holidays: dict[int, dict[date, str]],
    class_holidays: dict[tuple[int, str], dict[date, str]],
) -> bool:
    if d.weekday() >= 5 or d < child.start_date:
        return False
    if get_holiday_desc_for_child(child, d, global_holidays, school_holidays, class_holidays) is not None:
        return False
    return d not in cancelled_dates


def get_month_billable_dates(
    child: Child,
    year: int,
    month: int,
    global_holidays: dict[date, str],
    school_holidays: dict[int, dict[date, str]],
    class_holidays: dict[tuple[int, str], dict[date, str]],
    is_paid: bool,
) -> list[date]:
    today = now_pl().date()
    _, days_in_month = calendar.monthrange(year, month)
    cancelled_dates = {c.meal_date for c in child.cancellations}
    dates = []
    for day in range(1, days_in_month + 1):
        d = date(year, month, day)
        if not child_scheduled_on(child, d, cancelled_dates, global_holidays, school_holidays, class_holidays):
            continue
        if is_paid or d.day <= 3 or d >= today:
            dates.append(d)
    return dates


def calculate_parent_ledger(
    parent: User,
    target_year: int,
    target_month: int,
    global_holidays: dict[date, str],
    school_holidays: dict[int, dict[date, str]],
    class_holidays: dict[tuple[int, str], dict[date, str]],
) -> dict:
    today = now_pl().date()
    start_dates = [c.start_date for c in parent.children]
    if start_dates:
        earliest = min(start_dates)
        cur_y, cur_m = earliest.year, earliest.month
    else:
        cur_y, cur_m = target_year, target_month

    if (cur_y, cur_m) > (target_year, target_month):
        cur_y, cur_m = target_year, target_month

    carryover_in = 0.0
    result = {}

    while (cur_y, cur_m) <= (target_year, target_month):
        price = get_month_price(cur_y, cur_m)
        pay_rec = ParentMonthlyPayment.query.filter_by(
            parent_id=parent.id, year=cur_y, month=cur_m).first()
        paid = round(pay_rec.paid_amount, 2) if pay_rec else 0.0
        available = round(carryover_in + paid, 2)

        full_dates_count = 0
        for child in parent.children:
            full_dates_count += len(
                get_month_billable_dates(
                    child, cur_y, cur_m, global_holidays, school_holidays, class_holidays, is_paid=True
                )
            )
        full_cost = round(full_dates_count * price, 2)

        if available + 0.01 >= full_cost:
            is_paid = True
            billable_count = full_dates_count
            billable_cost = full_cost
            debt_current = 0.0
        else:
            billable_count = 0
            for child in parent.children:
                billable_count += len(
                    get_month_billable_dates(
                        child, cur_y, cur_m, global_holidays, school_holidays, class_holidays, is_paid=False
                    )
                )
            billable_cost = round(billable_count * price, 2)
            if available + 0.01 >= billable_cost:
                is_paid = True
                debt_current = 0.0
            else:
                is_paid = False
                debt_current = round(max(0.0, billable_cost - available), 2)

        end_balance = round(available - billable_cost, 2)
        is_blocked_now = (not is_paid) and (
            (cur_y, cur_m) < (today.year, today.month)
            or ((cur_y, cur_m) == (today.year, today.month) and today.day >= 4)
        )

        if (cur_y, cur_m) == (target_year, target_month):
            result = {
                "carryover_in": carryover_in,
                "paid_current": paid,
                "available_current": available,
                "eaten_count_current": billable_count,
                "eaten_cost_current": billable_cost,
                "price_current": price,
                "end_balance": end_balance,
                "debt_current": debt_current,
                "is_paid": is_paid,
                "is_blocked_now": is_blocked_now,
            }
            break

        carryover_in = end_balance
        cur_y, cur_m = shift_ym(cur_y, cur_m, 1)

    next_y, next_m = shift_ym(target_year, target_month, 1)
    next_price = get_month_price(next_y, next_m)
    next_meals_total = 0
    next_children_details = []

    for child in parent.children:
        n_dates = get_month_billable_dates(
            child, next_y, next_m, global_holidays, school_holidays, class_holidays, is_paid=True
        )
        n_cnt = len(n_dates)
        next_meals_total += n_cnt
        next_children_details.append({
            "child": child,
            "count": n_cnt,
            "cost": round(n_cnt * next_price, 2),
            "dates_str": ", ".join(d.strftime("%d.%m") for d in n_dates) if n_dates else "Brak",
        })

    next_planned_cost = round(next_meals_total * next_price, 2)
    surplus = max(0.0, result["end_balance"])
    to_pay_next = round(max(0.0, next_planned_cost - surplus), 2)

    result.update({
        "next_y": next_y,
        "next_m": next_m,
        "next_ym": format_ym(next_y, next_m),
        "next_month_name": f"{POLISH_MONTHS[next_m]} {next_y}",
        "next_price": next_price,
        "next_meals_total": next_meals_total,
        "next_planned_cost": next_planned_cost,
        "next_children_details": next_children_details,
        "to_pay_next": to_pay_next,
    })
    return result


def is_date_blocked_for_parent(
    parent: User,
    d: date,
    global_holidays: dict[date, str],
    school_holidays: dict[int, dict[date, str]],
    class_holidays: dict[tuple[int, str], dict[date, str]],
) -> bool:
    if d.day <= 3:
        return False
    ledger = calculate_parent_ledger(
        parent, d.year, d.month, global_holidays, school_holidays, class_holidays)
    return not ledger["is_paid"]


def build_daily_school_lists(
    target_date: date,
    school_id_filter: str,
    global_h: dict[date, str],
    school_h: dict[int, dict[date, str]],
    class_h: dict[tuple[int, str], dict[date, str]],
) -> dict:
    """Buduje listę uczniów na wybrany dzień dla WFO (podgląd, druk A4/PDF i eksport CSV)."""
    all_schools = School.query.order_by(School.name.asc()).all()
    if school_id_filter != "all":
        sel_id = safe_int(school_id_filter, 0)
        schools_to_show = [s for s in all_schools if s.id == sel_id]
        if not schools_to_show:
            school_id_filter = "all"
            schools_to_show = all_schools
    else:
        schools_to_show = all_schools

    schools_lists = []
    total_active = 0
    total_blocked = 0
    total_absent = 0

    for sch in schools_to_show:
        sch_children = Child.query.filter_by(school_id=sch.id).all()
        sch_children.sort(key=lambda c: (class_sort_key(
            normalize_class(c.school_class)), c.full_name.lower()))

        active = []
        blocked = []
        absent = []

        if target_date.weekday() < 5:
            blocked_cache: dict[int, bool] = {}
            for child in sch_children:
                if target_date < child.start_date:
                    continue
                norm_cls = normalize_class(child.school_class)
                hol_desc = get_holiday_desc_for_child(
                    child, target_date, global_h, school_h, class_h)
                cancelled_dates = {c.meal_date for c in child.cancellations}

                if hol_desc is not None:
                    absent.append({
                        "child": child,
                        "class_norm": norm_cls,
                        "status": "NIE JE",
                        "reason": f"Wolne / wycieczka ({hol_desc})",
                    })
                elif target_date in cancelled_dates:
                    absent.append({
                        "child": child,
                        "class_norm": norm_cls,
                        "status": "NIE JE",
                        "reason": "Odwołany przez rodzica",
                    })
                else:
                    if child.parent_id not in blocked_cache:
                        blocked_cache[child.parent_id] = is_date_blocked_for_parent(
                            child.parent, target_date, global_h, school_h, class_h
                        )
                    if blocked_cache[child.parent_id]:
                        blocked.append({
                            "child": child,
                            "class_norm": norm_cls,
                            "status": "NIE WYDAWAĆ (BRAK WPŁATY)",
                            "reason": "Brak pełnej wpłaty po 3. dniu miesiąca",
                        })
                    else:
                        active.append({
                            "child": child,
                            "class_norm": norm_cls,
                            "status": "WYDAĆ OBIAD",
                            "reason": "",
                        })

        total_active += len(active)
        total_blocked += len(blocked)
        total_absent += len(absent)

        schools_lists.append({
            "school": sch,
            "active": active,
            "blocked": blocked,
            "absent": absent,
        })

    return {
        "school_id_filter": school_id_filter,
        "schools_lists": schools_lists,
        "total_active": total_active,
        "total_blocked": total_blocked,
        "total_absent": total_absent,
    }


def credit_parent_payment(parent_id: int, year: int, month: int, amount: float, external_id: str) -> bool:
    tx = PaymentTransaction.query.filter_by(external_id=external_id).first()
    if tx and tx.status == "paid":
        return False

    try:
        if not tx:
            tx = PaymentTransaction(
                parent_id=parent_id,
                year=year,
                month=month,
                amount=amount,
                external_id=external_id,
                status="paid",
            )
            db.session.add(tx)
        else:
            tx.status = "paid"

        pay_rec = ParentMonthlyPayment.query.filter_by(
            parent_id=parent_id, year=year, month=month).first()
        if not pay_rec:
            pay_rec = ParentMonthlyPayment(
                parent_id=parent_id, year=year, month=month, paid_amount=round(amount, 2))
            db.session.add(pay_rec)
        else:
            pay_rec.paid_amount = round(pay_rec.paid_amount + amount, 2)

        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def is_valid_person_name(name: str) -> bool:
    cleaned = " ".join(name.strip().split())
    if len(cleaned) < 4 or len(cleaned) > 100:
        return False
    parts = cleaned.split(" ")
    if len(parts) < 2:
        return False
    return all(any(ch.isalpha() for ch in p) for p in parts)


# --- AUTOMATYCZNE PRZYPOMNIENIA I PONAGLENIA (DZIEŃ 2, 3, 4+) ---

def process_payment_reminders(simulated_day: int | None = None, base_url: str | None = None) -> int:
    today = now_pl().date()
    effective_day = simulated_day if simulated_day is not None else today.day
    if effective_day <= 1:
        return 0

    site_url = (base_url or APP_BASE_URL).rstrip("/")
    pay_link = f"{site_url}/login"
    global_h, school_h, class_h = build_holidays_lookup()
    month_name = f"{POLISH_MONTHS[today.month]} {today.year}"
    sent_count = 0

    for parent in User.query.filter_by(role="RD", is_verified=True).all():
        if not parent.children:
            continue

        ledger = calculate_parent_ledger(
            parent, today.year, today.month, global_h, school_h, class_h)
        if ledger["is_paid"] or ledger["debt_current"] <= 0:
            continue

        if simulated_day is None:
            already_sent = PaymentReminderLog.query.filter_by(
                parent_id=parent.id, year=today.year, month=today.month, sent_date=today
            ).first()
            if already_sent:
                continue

        debt = ledger["debt_current"]
        children_names = ", ".join(
            f"{c.full_name} ({c.school.name}, kl. {c.school_class})" for c in parent.children
        )

        if effective_day == 2:
            rem_type = "day2_reminder"
            subject = f"Przypomnienie o opłacie za obiady szkolne — {month_name}"
            body = (
                f"Dzień dobry,\n\n"
                f"Przypominamy o uregulowaniu opłaty za obiady szkolne ({children_names}) za miesiąc {month_name}.\n"
                f"Kwota do zapłaty: {debt:.2f} zł.\n\n"
                f"Ostateczny termin płatności upływa jutro (3. dnia miesiąca).\n"
                f"Opłać online (BLIK / Przelew) pod linkiem:\n{pay_link}\n\n"
                f"Pozdrawiamy,\nZajazd — Obiady Szkolne"
            )
        elif effective_day == 3:
            rem_type = "day3_warning"
            subject = f"PILNE PONAGLENIE: Jutro blokada obiadów — {month_name}"
            body = (
                f"Dzień dobry,\n\n"
                f"PONAGLENIE DO ZAPŁATY: Na koncie nie odnotowaliśmy jeszcze wpłaty za obiady ({children_names}) za miesiąc {month_name}.\n"
                f"Brakująca kwota: {debt:.2f} zł.\n\n"
                f"UWAGA: Dzisiaj (3. dzień miesiąca) mija ostateczny termin płatności. "
                f"Jeżeli wpłata nie wpłynie dzisiaj, JUTRO (4. dnia miesiąca) obiady dla dziecka zostaną automatycznie zablokowane.\n\n"
                f"Opłać teraz online:\n{pay_link}\n\n"
                f"Pozdrawiamy,\nZajazd — Obiady Szkolne"
            )
        else:
            rem_type = "day4_blocked"
            subject = f"BLOKADA OBIADÓW: Brak wpłaty za {month_name}"
            body = (
                f"Dzień dobry,\n\n"
                f"Z powodu braku wpłaty po 3. dniu miesiąca obiady dla dziecka ({children_names}) za miesiąc {month_name} są obecnie ZABLOKOWANE.\n"
                f"Kwota do uregulowania: {debt:.2f} zł.\n\n"
                f"Aby odblokować posiłki, wejdź pod link, zaloguj się i kliknij przycisk płatności online:\n{pay_link}\n\n"
                f"Pozdrawiamy,\nZajazd — Obiady Szkolne"
            )

        send_email(parent.email, subject, body)

        if simulated_day is None:
            try:
                db.session.add(PaymentReminderLog(
                    parent_id=parent.id,
                    year=today.year,
                    month=today.month,
                    sent_date=today,
                    reminder_type=rem_type,
                ))
                db.session.commit()
            except IntegrityError:
                db.session.rollback()

        sent_count += 1

    return sent_count


def background_reminder_worker():
    while True:
        try:
            current = now_pl()
            if current.hour >= 8 and current.day >= 2:
                with app.app_context():
                    process_payment_reminders()
        except Exception as exc:
            print(f"[AUTOMAT PRZYPOMNIEŃ]: {exc}")
        time_module.sleep(1800)


# --- DEKORATORY DOSTĘPU ---

def login_required(role=None):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            user_id = session.get("user_id")
            if not user_id:
                return redirect(url_for("login"))
            user = db.session.get(User, user_id)
            if not user or not user.is_verified:
                session.clear()
                return redirect(url_for("login"))
            if role and user.role != role:
                flash("Brak uprawnień do tej sekcji.", "error")
                return redirect(url_for("index"))
            return f(user, *args, **kwargs)
        return wrapped
    return decorator


# --- TRASY LOGOWANIA, REJESTRACJI I REGULAMINU ---

@app.route("/")
def index():
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    user = db.session.get(User, user_id)
    if not user:
        session.clear()
        return redirect(url_for("login"))
    if user.role == "WFO":
        return redirect(url_for("wfo_dashboard"))
    return redirect(url_for("parent_dashboard"))


@app.route("/regulamin")
def terms():
    return render_template("regulamin.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        rodo = request.form.get("rodo")

        if not email or len(password) < 6:
            flash("Podaj poprawny adres e-mail oraz hasło (min. 6 znaków).", "error")
            return redirect(url_for("register"))
        if not rodo:
            flash("Musisz zaakceptować regulamin (w tym zasadę blokady obiadów po 3. dniu miesiąca przy braku wpłaty).", "error")
            return redirect(url_for("register"))

        existing_user = User.query.filter_by(email=email).first()
        if existing_user:
            if existing_user.is_verified:
                flash(
                    "Konto z tym adresem e-mail jest już potwierdzone i aktywne. Zaloguj się poniżej.", "info")
                return redirect(url_for("login"))

            code = f"{secrets.randbelow(900000) + 100000}"
            existing_user.password_hash = generate_password_hash(password)
            existing_user.verification_code = code
            existing_user.rodo_accepted_at = datetime.utcnow()
            db.session.commit()

            sent_real = send_email(
                email,
                "Nowy kod weryfikacyjny — Zajazd Obiady Szkolne",
                f"Twój nowy 6-cyfrowy kod potwierdzający rejestrację konta to: {code}",
            )
            session["pending_email"] = email
            if sent_real:
                flash(
                    f"Konto nie zostało jeszcze potwierdzone. Wysłaliśmy nowy kod na {email}.", "info")
            elif DEBUG_MODE:
                flash(
                    f"Konto nie zostało jeszcze potwierdzone. Tryb testowy — Twój nowy kod to: {code}", "info")
            else:
                flash("Konto nie zostało jeszcze potwierdzone, a wysyłka e-mail jest chwilowo niedostępna. Skontaktuj się z administratorem.", "error")
            return redirect(url_for("verify"))

        code = f"{secrets.randbelow(900000) + 100000}"
        user = User(
            email=email,
            password_hash=generate_password_hash(password),
            role="RD",
            is_verified=False,
            verification_code=code,
            rodo_accepted_at=datetime.utcnow(),
        )
        try:
            db.session.add(user)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            session["pending_email"] = email
            return redirect(url_for("verify"))

        sent_real = send_email(
            email,
            "Kod weryfikacyjny — Zajazd Obiady Szkolne",
            f"Twój 6-cyfrowy kod potwierdzający rejestrację konta to: {code}",
        )
        session["pending_email"] = email
        if sent_real:
            flash(
                f"Wysłaliśmy 6-cyfrowy kod weryfikacyjny na adres {email}. Sprawdź skrzynkę (oraz folder Spam).", "success")
        elif DEBUG_MODE:
            flash(
                f"Tryb testowy (brak skonfigurowanego konta Gmail) — Twój kod weryfikacyjny to: {code}", "info")
        else:
            flash(
                "Wysyłka e-mail jest chwilowo niedostępna. Skontaktuj się z administratorem.", "error")
        return redirect(url_for("verify"))

    return render_template("register.html")


@app.route("/verify", methods=["GET", "POST"])
def verify():
    email = session.get("pending_email")
    if not email:
        return redirect(url_for("login"))

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        user = User.query.filter_by(email=email).first()
        if user and user.verification_code == code:
            user.is_verified = True
            user.verification_code = None
            db.session.commit()
            session.pop("pending_email", None)
            session["user_id"] = user.id
            flash("Adres e-mail potwierdzony! Witamy w systemie.", "success")
            return redirect(url_for("parent_dashboard"))
        flash("Nieprawidłowy kod weryfikacyjny.", "error")

    return render_template("verify.html", email=email)


@app.route("/verify/resend", methods=["POST"])
def resend_verification():
    email = session.get("pending_email")
    if not email:
        return redirect(url_for("login"))

    user = User.query.filter_by(email=email).first()
    if user and not user.is_verified:
        code = f"{secrets.randbelow(900000) + 100000}"
        user.verification_code = code
        db.session.commit()
        sent_real = send_email(
            email,
            "Ponowny kod weryfikacyjny — Zajazd Obiady Szkolne",
            f"Twój 6-cyfrowy kod potwierdzający rejestrację konta to: {code}",
        )
        if sent_real:
            flash(
                f"Wysłano nowy kod na {email}. Sprawdź skrzynkę oraz folder Spam.", "success")
        elif DEBUG_MODE:
            flash(f"Tryb testowy — Twój nowy kod to: {code}", "info")
        else:
            flash(
                "Wysyłka e-mail jest chwilowo niedostępna. Skontaktuj się z administratorem.", "error")

    return redirect(url_for("verify"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()

        if not user or not check_password_hash(user.password_hash, password):
            flash("Błędny adres e-mail lub hasło.", "error")
            return redirect(url_for("login"))
        if not user.is_verified:
            session["pending_email"] = user.email
            flash("Najpierw potwierdź swój adres e-mail kodem.", "error")
            return redirect(url_for("verify"))

        session["user_id"] = user.id
        return redirect(url_for("index"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --- PANEL RODZICA (RD) ---

@app.route("/rodzic")
@login_required(role="RD")
def parent_dashboard(user: User):
    year, month = parse_ym(request.args.get("ym"))
    prev_y, prev_m = shift_ym(year, month, -1)
    next_y, next_m = shift_ym(year, month, 1)

    setting = Setting.query.first()
    schools = School.query.order_by(School.name.asc()).all()
    month_price = get_month_price(year, month)
    global_h, school_h, class_h = build_holidays_lookup()
    ledger = calculate_parent_ledger(
        user, year, month, global_h, school_h, class_h)

    cal = calendar.Calendar(firstweekday=0)
    month_weeks = cal.monthdatescalendar(year, month)

    children_data = []
    for child in user.children:
        cancelled_dates = {c.meal_date for c in child.cancellations}
        billable_dates = get_month_billable_dates(
            child, year, month, global_h, school_h, class_h, is_paid=ledger["is_paid"]
        )
        eaten_count = len(billable_dates)
        weeks_view = []
        for week in month_weeks:
            days_view = []
            for d in week:
                in_month = d.month == month
                is_weekend = d.weekday() >= 5
                holiday_desc = get_holiday_desc_for_child(
                    child, d, global_h, school_h, class_h
                ) if in_month else None
                is_holiday = holiday_desc is not None
                is_before_start = d < child.start_date
                is_cancelled = d in cancelled_dates
                is_blocked = (
                    in_month
                    and not is_weekend
                    and not is_holiday
                    and not is_before_start
                    and not is_cancelled
                    and (d.day >= 4 and not ledger["is_paid"])
                )
                is_eating = (
                    in_month
                    and not is_weekend
                    and not is_holiday
                    and not is_before_start
                    and not is_cancelled
                    and not is_blocked
                )
                can_edit = in_month and not is_weekend and not is_holiday and not is_before_start and can_modify_meal(
                    d)
                days_view.append({
                    "date": d,
                    "day_num": d.day,
                    "in_month": in_month,
                    "is_weekend": is_weekend,
                    "is_holiday": is_holiday,
                    "holiday_desc": holiday_desc or "",
                    "is_before_start": is_before_start,
                    "is_blocked": is_blocked,
                    "is_eating": is_eating,
                    "can_edit": can_edit,
                })
            weeks_view.append(days_view)

        children_data.append({
            "child": child,
            "weeks": weeks_view,
            "eaten_count": eaten_count,
            "estimated_cost": round(eaten_count * month_price, 2),
            "remaining_edits": max(0, MAX_PARENT_CHILD_EDITS - child.edit_count),
        })

    return render_template(
        "parent.html",
        user=user,
        schools=schools,
        children_data=children_data,
        year=year,
        month=month,
        month_label=f"{POLISH_MONTHS[month]} {year}",
        current_ym=format_ym(year, month),
        prev_ym=format_ym(prev_y, prev_m),
        next_ym=format_ym(next_y, next_m),
        month_price=month_price,
        setting=setting,
        ledger=ledger,
        next_start=first_available_date(),
        max_edits=MAX_PARENT_CHILD_EDITS,
    )


@app.route("/rodzic/dodaj-dziecko", methods=["POST"])
@login_required(role="RD")
def add_child(user: User):
    full_name = " ".join(request.form.get("full_name", "").strip().split())
    school_id = safe_int(request.form.get("school_id", 0))
    school_class = normalize_class(request.form.get("school_class", ""))

    school = db.session.get(School, school_id) if school_id else None
    if not school:
        flash("Wybierz szkołę z dostępnych kafelków.", "error")
        return redirect(url_for("parent_dashboard"))

    if not is_valid_person_name(full_name):
        flash("Podaj pełne imię i nazwisko dziecka (co najmniej dwa wyrazy, bez samych cyfr).", "error")
        return redirect(url_for("parent_dashboard"))

    if not school_class or len(school_class) > 20:
        flash("Podaj poprawną klasę (np. 3B lub 5C).", "error")
        return redirect(url_for("parent_dashboard"))

    duplicate = Child.query.filter_by(
        parent_id=user.id,
        full_name=full_name,
        school_id=school.id,
        school_class=school_class,
    ).first()
    if duplicate:
        flash(
            f"Dziecko {full_name} ({school.name}, kl. {school_class}) jest już przypisane do Twojego konta.", "info")
        return redirect(url_for("parent_dashboard"))

    start_dt = first_available_date(school.id, school_class)
    child = Child(
        full_name=full_name,
        school_id=school.id,
        school_class=school_class,
        start_date=start_dt,
        edit_count=0,
        parent_id=user.id,
    )
    db.session.add(child)
    db.session.flush()
    db.session.add(ChildAuditLog(
        child_id=child.id,
        changed_by=f"Rodzic ({user.email})",
        change_summary=f"Dodano dziecko: {full_name} | Szkoła: {school.name} | Klasa: {school_class}",
    ))
    db.session.commit()

    flash(
        f"Dodano dziecko: {full_name} ({school.name}, kl. {school_class}). "
        f"Obiady naliczają się od {start_dt.strftime('%d.%m.%Y')}.",
        "success",
    )
    return redirect(url_for("parent_dashboard"))


@app.route("/rodzic/edytuj-dziecko", methods=["POST"])
@login_required(role="RD")
def edit_child(user: User):
    child_id = safe_int(request.form.get("child_id", 0))
    ym = request.form.get("ym", "")
    child = Child.query.filter_by(id=child_id, parent_id=user.id).first()

    if not child:
        flash("Nie znaleziono dziecka.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    if child.edit_count >= MAX_PARENT_CHILD_EDITS:
        flash(
            f"Wykorzystano już limit {MAX_PARENT_CHILD_EDITS} samodzielnych poprawek dla tego dziecka. "
            f"W celu dalszej korekty skontaktuj się z firmą Zajazd.",
            "error",
        )
        return redirect(url_for("parent_dashboard", ym=ym))

    new_name = " ".join(request.form.get("full_name", "").strip().split())
    new_school_id = safe_int(request.form.get("school_id", 0))
    new_class = normalize_class(request.form.get("school_class", ""))
    new_school = db.session.get(
        School, new_school_id) if new_school_id else None

    if not new_school:
        flash("Wybierz poprawną szkołę z listy.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    if not is_valid_person_name(new_name):
        flash("Podaj poprawne imię i nazwisko dziecka (co najmniej dwa wyrazy).", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    if not new_class or len(new_class) > 20:
        flash("Podaj poprawną klasę (np. 3B).", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    changes = []
    if child.full_name != new_name:
        changes.append(f"Imię i nazwisko: '{child.full_name}' -> '{new_name}'")
        child.full_name = new_name
    if child.school_id != new_school.id:
        changes.append(f"Szkoła: '{child.school.name}' -> '{new_school.name}'")
        child.school_id = new_school.id
    if child.school_class != new_class:
        changes.append(f"Klasa: '{child.school_class}' -> '{new_class}'")
        child.school_class = new_class

    if not changes:
        flash("Nie wprowadzono żadnych zmian w danych dziecka.", "info")
        return redirect(url_for("parent_dashboard", ym=ym))

    child.edit_count += 1
    db.session.add(ChildAuditLog(
        child_id=child.id,
        changed_by=f"Rodzic ({user.email})",
        change_summary="; ".join(changes),
    ))
    db.session.commit()

    remaining = MAX_PARENT_CHILD_EDITS - child.edit_count
    flash(
        f"Zapisano poprawkę danych dziecka. Pozostały limit samodzielnych zmian: {remaining}.", "success")
    return redirect(url_for("parent_dashboard", ym=ym))


@app.route("/rodzic/przelacz-obiad-ajax", methods=["POST"])
@login_required(role="RD")
def toggle_meal_ajax(user: User):
    data = request.get_json(silent=True) or {}
    child_id = safe_int(data.get("child_id", 0))
    date_str = str(data.get("meal_date", ""))
    ym = str(data.get("ym", ""))

    child = Child.query.filter_by(id=child_id, parent_id=user.id).first()
    if not child:
        return jsonify({"ok": False, "error": "Nie znaleziono dziecka."}), 404

    try:
        target_date = date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"ok": False, "error": "Nieprawidłowa data."}), 400

    global_h, school_h, class_h = build_holidays_lookup()
    if (
        target_date.weekday() >= 5
        or target_date < child.start_date
        or get_holiday_desc_for_child(child, target_date, global_h, school_h, class_h) is not None
    ):
        return jsonify({"ok": False, "error": "Ten dzień jest wyłączony z obiadów (święto/wycieczka)."}), 400

    if not can_modify_meal(target_date):
        return jsonify({"ok": False, "error": "Minęła godz. 22:00 dnia poprzedniego — zmiana zablokowana."}), 400

    year, month = parse_ym(ym)
    ledger_before = calculate_parent_ledger(
        user, year, month, global_h, school_h, class_h)
    was_paid = ledger_before["is_paid"]

    try:
        existing = MealCancellation.query.filter_by(
            child_id=child.id, meal_date=target_date).first()
        if existing:
            db.session.delete(existing)
            is_eating = True
            msg = f"Przywrócono obiad na {target_date.strftime('%d.%m.%Y')}."
        else:
            db.session.add(MealCancellation(
                child_id=child.id, meal_date=target_date))
            is_eating = False
            msg = f"Odwołano obiad na {target_date.strftime('%d.%m.%Y')}."
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"ok": False, "error": "Zmiana jest już przetwarzana, spróbuj za sekundę."}), 409

    month_price = get_month_price(year, month)
    ledger = calculate_parent_ledger(
        user, year, month, global_h, school_h, class_h)
    billable_dates = get_month_billable_dates(
        child, year, month, global_h, school_h, class_h, is_paid=ledger["is_paid"]
    )
    eaten_count = len(billable_dates)
    estimated_cost = round(eaten_count * month_price, 2)
    is_blocked = (target_date.day >= 4) and (not ledger["is_paid"])

    return jsonify({
        "ok": True,
        "status_changed": (was_paid != ledger["is_paid"]),
        "is_eating": is_eating and not is_blocked,
        "is_blocked": is_blocked,
        "eaten_count": eaten_count,
        "estimated_cost": f"{estimated_cost:.2f}",
        "eaten_cost_current": f"{ledger['eaten_cost_current']:.2f}",
        "end_balance": f"{max(0.0, ledger['end_balance']):.2f}",
        "debt_current": f"{ledger['debt_current']:.2f}",
        "to_pay_next": f"{ledger['to_pay_next']:.2f}",
        "message": msg,
    })


@app.route("/rodzic/nieobecnosc-zakres", methods=["POST"])
@login_required(role="RD")
def bulk_absence(user: User):
    child_id = safe_int(request.form.get("child_id", 0))
    date_from_str = request.form.get("date_from", "")
    date_to_str = request.form.get("date_to", "")
    action = request.form.get("action", "cancel")
    ym = request.form.get("ym", "")

    child = Child.query.filter_by(id=child_id, parent_id=user.id).first()
    if not child:
        flash("Nie znaleziono dziecka.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    try:
        d_from = date.fromisoformat(date_from_str)
        d_to = date.fromisoformat(date_to_str) if date_to_str else d_from
    except ValueError:
        flash("Wybierz poprawną datę początkową i końcową.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    if d_to < d_from:
        flash("Data końcowa nie może być wcześniejsza niż początkowa.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    if (d_to - d_from).days > 62:
        flash("Jednorazowo można zaznaczyć zakres maksymalnie do 62 dni.", "error")
        return redirect(url_for("parent_dashboard", ym=ym))

    global_h, school_h, class_h = build_holidays_lookup()
    changed = 0
    skipped_deadline = 0
    cur = d_from

    while cur <= d_to:
        is_school_day = (
            cur.weekday() < 5
            and cur >= child.start_date
            and get_holiday_desc_for_child(child, cur, global_h, school_h, class_h) is None
        )
        if is_school_day:
            if not can_modify_meal(cur):
                skipped_deadline += 1
            else:
                existing = MealCancellation.query.filter_by(
                    child_id=child.id, meal_date=cur).first()
                if action == "cancel" and not existing:
                    db.session.add(MealCancellation(
                        child_id=child.id, meal_date=cur))
                    changed += 1
                elif action == "restore" and existing:
                    db.session.delete(existing)
                    changed += 1
        cur += timedelta(days=1)

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()

    verb = "Odwołano" if action == "cancel" else "Przywrócono"
    extra = f" (pominięto {skipped_deadline} dni po godz. 22:00 dnia poprzedniego)" if skipped_deadline else ""
    flash(
        f"{verb} {changed} obiadów dla dziecka {child.full_name} "
        f"w okresie {d_from.strftime('%d.%m.%Y')} – {d_to.strftime('%d.%m.%Y')}{extra}.",
        "success",
    )
    return redirect(url_for("parent_dashboard", ym=format_ym(d_from.year, d_from.month)))


# --- BRAMKA PŁATNICZA (STRIPE + SYMULATOR LOKALNY) ---

@app.route("/rodzic/zaplac", methods=["POST"])
@login_required(role="RD")
def start_payment(user: User):
    ym = request.form.get("ym", "")
    year, month = parse_ym(ym)
    norm_ym = format_ym(year, month)

    if not user.children:
        flash("Najpierw przypisz dziecko do szkoły.", "error")
        return redirect(url_for("parent_dashboard", ym=norm_ym))

    global_h, school_h, class_h = build_holidays_lookup()
    ledger = calculate_parent_ledger(
        user, year, month, global_h, school_h, class_h)
    amount = round(ledger["debt_current"], 2)

    if amount < 1.0:
        flash(
            "Brak kwoty do zapłaty dla tego miesiąca (saldo jest już uregulowane).", "info")
        return redirect(url_for("parent_dashboard", ym=norm_ym))

    if STRIPE_SECRET_KEY:
        checkout_session = stripe.checkout.Session.create(
            payment_method_types=["card", "blik", "p24"],
            customer_email=user.email,
            line_items=[{
                "price_data": {
                    "currency": "pln",
                    "product_data": {
                        "name": f"Obiady szkolne Zajazd — {POLISH_MONTHS[month]} {year}",
                    },
                    "unit_amount": int(round(amount * 100)),
                },
                "quantity": 1,
            }],
            mode="payment",
            metadata={
                "parent_id": str(user.id),
                "year": str(year),
                "month": str(month),
                "amount": f"{amount:.2f}",
            },
            success_url=url_for("payment_success", ym=norm_ym, _external=True),
            cancel_url=url_for("parent_dashboard", ym=norm_ym, _external=True),
        )
        return redirect(checkout_session.url, code=303)

    if not DEBUG_MODE:
        flash("Płatności online są chwilowo niedostępne (brak konfiguracji bramki Stripe).", "error")
        return redirect(url_for("parent_dashboard", ym=norm_ym))

    return render_template(
        "test_payment.html",
        user=user,
        ym=norm_ym,
        month_label=f"{POLISH_MONTHS[month]} {year}",
        amount=amount,
    )


@app.route("/rodzic/zaplac/symulacja-ok", methods=["POST"])
@login_required(role="RD")
def simulate_payment_ok(user: User):
    if STRIPE_SECRET_KEY or not DEBUG_MODE:
        return "Niedostępne", 403

    ym = request.form.get("ym", "")
    year, month = parse_ym(ym)
    norm_ym = format_ym(year, month)

    global_h, school_h, class_h = build_holidays_lookup()
    ledger = calculate_parent_ledger(
        user, year, month, global_h, school_h, class_h)
    amount = round(ledger["debt_current"], 2)

    if amount < 1.0:
        flash("Brak kwoty do zapłaty dla tego miesiąca.", "info")
        return redirect(url_for("parent_dashboard", ym=norm_ym))

    fake_tx_id = f"test_blik_{user.id}_{year}_{month}_{int(datetime.utcnow().timestamp())}"
    if credit_parent_payment(user.id, year, month, amount, fake_tx_id):
        flash(
            f"Płatność BLIK ({amount:.2f} zł) zaksięgowana! Obiady na {POLISH_MONTHS[month]} {year} są aktywne.", "success")
    else:
        flash("Ta płatność została już wcześniej zaksięgowana.", "info")
    return redirect(url_for("parent_dashboard", ym=norm_ym))


@app.route("/rodzic/platnosc-sukces")
@login_required(role="RD")
def payment_success(user: User):
    ym = request.args.get("ym", "")
    flash("Powrót z bramki płatniczej. Wpłata zostanie zaksięgowana natychmiast po potwierdzeniu przez bank/BLIK.", "info")
    return redirect(url_for("parent_dashboard", ym=ym))


@app.route("/stripe/webhook", methods=["POST"])
@csrf.exempt
def stripe_webhook():
    if not STRIPE_WEBHOOK_SECRET:
        return "Webhook secret not configured", 400

    payload = request.get_data()
    sig_header = request.headers.get("Stripe-Signature", "")

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except Exception:
        return "Invalid signature", 400

    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session_obj = event["data"]["object"]
        if session_obj.get("payment_status") == "paid":
            meta = session_obj.get("metadata", {})
            parent_id = safe_int(meta.get("parent_id", 0))
            year = safe_int(meta.get("year", 0))
            month = safe_int(meta.get("month", 0))
            amount_total = session_obj.get("amount_total")
            amount = round(
                amount_total / 100.0, 2) if amount_total is not None else safe_float(meta.get("amount"), 0.0)
            ext_id = session_obj.get("id", "")
            if parent_id and year and month and amount is not None and amount > 0:
                credit_parent_payment(parent_id, year, month, amount, ext_id)

    return "OK", 200


@app.route("/cron/przypomnienia")
def cron_daily_reminders():
    if not CRON_SECRET or not secrets.compare_digest(request.args.get("key", ""), CRON_SECRET):
        return "Brak autoryzacji", 403
    sent = process_payment_reminders(base_url=APP_BASE_URL)
    return f"Wyslano przypomnienia: {sent}", 200


# --- PANEL WŁAŚCICIELA FIRMY OBIADOWEJ (WFO) ---

@app.route("/wfo")
@login_required(role="WFO")
def wfo_dashboard(user: User):
    today = now_pl().date()
    tomorrow = today + timedelta(days=1)

    list_date = parse_date_arg(request.args.get("list_date"), today)
    year, month = parse_ym(request.args.get("ym"))
    selected_school_id = request.args.get("school_id", "all")
    prev_y, prev_m = shift_ym(year, month, -1)
    next_y, next_m = shift_ym(year, month, 1)

    setting = Setting.query.first()
    schools = School.query.order_by(School.name.asc()).all()
    month_price = get_month_price(year, month)
    holidays = SchoolHoliday.query.order_by(
        SchoolHoliday.holiday_date.asc(),
        SchoolHoliday.school_id.asc(),
        SchoolHoliday.school_class.asc(),
    ).all()
    global_h, school_h, class_h = build_holidays_lookup()

    classes_by_school = {}
    for sch in schools:
        sch_children = Child.query.filter_by(school_id=sch.id).all()
        classes_by_school[str(sch.id)] = sorted(
            {normalize_class(c.school_class) for c in sch_children}, key=class_sort_key
        )

    today_summary = build_daily_school_lists(
        today, "all", global_h, school_h, class_h)
    tomorrow_summary = build_daily_school_lists(
        tomorrow, "all", global_h, school_h, class_h)

    if list_date == today and selected_school_id == "all":
        daily_data = today_summary
    elif list_date == tomorrow and selected_school_id == "all":
        daily_data = tomorrow_summary
    else:
        daily_data = build_daily_school_lists(
            list_date, selected_school_id, global_h, school_h, class_h)
    selected_school_id = daily_data["school_id_filter"]

    parents_ledgers = []
    children_monthly = []
    total_month_meals = 0
    total_month_value = 0.0
    total_month_paid = 0.0

    for parent in User.query.filter_by(role="RD", is_verified=True).order_by(User.email).all():
        ledger = calculate_parent_ledger(
            parent, year, month, global_h, school_h, class_h)
        total_month_meals += ledger["eaten_count_current"]
        total_month_value += ledger["eaten_cost_current"]
        total_month_paid += ledger["paid_current"]
        parents_ledgers.append({
            "parent": parent,
            "children_names": ", ".join(
                f"{c.full_name} ({c.school.name}, kl. {c.school_class})" for c in parent.children
            ) or "Brak przypisanych dzieci",
            "ledger": ledger,
        })

        for child in parent.children:
            if selected_school_id != "all" and str(child.school_id) != selected_school_id:
                continue
            b_dates = get_month_billable_dates(
                child, year, month, global_h, school_h, class_h, is_paid=ledger["is_paid"]
            )
            cnt = len(b_dates)
            children_monthly.append({
                "child": child,
                "parent_email": parent.email,
                "is_paid": ledger["is_paid"],
                "is_blocked_now": ledger["is_blocked_now"],
                "count": cnt,
                "amount": round(cnt * month_price, 2),
                "dates_list": ", ".join(d.strftime("%d.%m") for d in b_dates) if b_dates else "Brak",
            })

    reminder_logs = (
        PaymentReminderLog.query.filter_by(year=year, month=month)
        .order_by(PaymentReminderLog.sent_date.desc(), PaymentReminderLog.id.desc())
        .limit(20)
        .all()
    )
    audit_logs = ChildAuditLog.query.order_by(
        ChildAuditLog.changed_at.desc()).limit(25).all()

    return render_template(
        "wfo.html",
        today=today,
        tomorrow=tomorrow,
        list_date=list_date,
        list_weekday=POLISH_WEEKDAYS[list_date.weekday()],
        prev_list_date=(list_date - timedelta(days=1)).isoformat(),
        next_list_date=(list_date + timedelta(days=1)).isoformat(),
        daily_data=daily_data,
        total_today_active=today_summary["total_active"],
        total_tomorrow_active=tomorrow_summary["total_active"],
        schools=schools,
        classes_by_school=classes_by_school,
        selected_school_id=selected_school_id,
        year=year,
        month=month,
        month_label=f"{POLISH_MONTHS[month]} {year}",
        current_ym=format_ym(year, month),
        prev_ym=format_ym(prev_y, prev_m),
        next_ym=format_ym(next_y, next_m),
        month_price=month_price,
        holidays=holidays,
        children_monthly=children_monthly,
        parents_ledgers=parents_ledgers,
        reminder_logs=reminder_logs,
        audit_logs=audit_logs,
        total_month_meals=total_month_meals,
        total_month_value=round(total_month_value, 2),
        total_month_paid=round(total_month_paid, 2),
        setting=setting,
    )


@app.route("/wfo/drukuj-liste")
@login_required(role="WFO")
def wfo_print_list(user: User):
    today = now_pl().date()
    target_date = parse_date_arg(request.args.get("date"), today)
    school_id_filter = request.args.get("school_id", "all")
    include_absent = request.args.get("include_absent", "1") == "1"

    all_schools = School.query.order_by(School.name.asc()).all()
    global_h, school_h, class_h = build_holidays_lookup()
    daily = build_daily_school_lists(
        target_date, school_id_filter, global_h, school_h, class_h)

    return render_template(
        "wfo_print.html",
        target_date=target_date,
        weekday_name=POLISH_WEEKDAYS[target_date.weekday()],
        generated_at=now_pl(),
        all_schools=all_schools,
        selected_school_id=daily["school_id_filter"],
        include_absent=include_absent,
        daily=daily,
    )


@app.route("/wfo/eksport-csv")
@login_required(role="WFO")
def wfo_export_csv(user: User):
    today = now_pl().date()
    target_date = parse_date_arg(request.args.get("date"), today)
    school_id_filter = request.args.get("school_id", "all")
    include_absent = request.args.get("include_absent", "1") == "1"

    global_h, school_h, class_h = build_holidays_lookup()
    daily = build_daily_school_lists(
        target_date, school_id_filter, global_h, school_h, class_h)

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Data", "Szkoła", "Klasa", "Imię i nazwisko",
                    "Status", "Powód / Uwagi", "Wydano"])

    if target_date.weekday() >= 5:
        writer.writerow([target_date.strftime("%d.%m.%Y"), "—",
                        "—", "Weekend — brak wydawania obiadów", "—", "—", "—"])
    else:
        for entry in daily["schools_lists"]:
            sch_name = entry["school"].name
            for row in entry["active"]:
                writer.writerow([
                    target_date.strftime("%d.%m.%Y"),
                    csv_safe(sch_name),
                    csv_safe(row["class_norm"]),
                    csv_safe(row["child"].full_name),
                    csv_safe(row["status"]),
                    "",
                    "",
                ])
            for row in entry["blocked"]:
                writer.writerow([
                    target_date.strftime("%d.%m.%Y"),
                    csv_safe(sch_name),
                    csv_safe(row["class_norm"]),
                    csv_safe(row["child"].full_name),
                    csv_safe(row["status"]),
                    csv_safe(row["reason"]),
                    "NIE WYDAWAĆ",
                ])
            if include_absent:
                for row in entry["absent"]:
                    writer.writerow([
                        target_date.strftime("%d.%m.%Y"),
                        csv_safe(sch_name),
                        csv_safe(row["class_norm"]),
                        csv_safe(row["child"].full_name),
                        csv_safe(row["status"]),
                        csv_safe(row["reason"]),
                        "—",
                    ])

    csv_bytes = output.getvalue().encode("utf-8-sig")
    filename = f"lista_obiadow_{target_date.isoformat()}.csv"
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/wfo/szkoly/dodaj", methods=["POST"])
@login_required(role="WFO")
def wfo_add_school(user: User):
    name = " ".join(request.form.get("name", "").strip().split())
    address = " ".join(request.form.get("address", "").strip().split())
    ym = request.form.get("ym", "")

    if not name:
        flash("Podaj nazwę szkoły.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    if School.query.filter_by(name=name).first():
        flash("Szkoła o takiej nazwie już istnieje na liście.", "info")
        return redirect(url_for("wfo_dashboard", ym=ym))

    try:
        db.session.add(School(name=name, address=address))
        db.session.commit()
        flash(
            f"Dodano placówkę: {name}. Rodzice mogą ją już wybierać z kafelków.", "success")
    except IntegrityError:
        db.session.rollback()
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/szkoly/usun", methods=["POST"])
@login_required(role="WFO")
def wfo_delete_school(user: User):
    school_id = safe_int(request.form.get("school_id", 0))
    ym = request.form.get("ym", "")
    school = db.session.get(School, school_id) if school_id else None
    if school:
        if school.children:
            flash(
                f"Nie można usunąć szkoły '{school.name}', ponieważ są do niej przypisane dzieci.", "error")
        else:
            SchoolHoliday.query.filter_by(school_id=school.id).delete()
            db.session.delete(school)
            db.session.commit()
            flash(f"Usunięto placówkę: {school.name}.", "info")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/wyslij-przypomnienia", methods=["POST"])
@login_required(role="WFO")
def wfo_send_reminders(user: User):
    ym = request.form.get("ym", "")
    sim_day_raw = request.form.get("simulated_day", "").strip()
    sim_day = int(sim_day_raw) if sim_day_raw.isdigit() else None

    sent = process_payment_reminders(
        simulated_day=sim_day, base_url=APP_BASE_URL)
    if sim_day:
        flash(
            f"Tryb testowy (symulacja {sim_day}. dnia miesiąca): wygenerowano {sent} wiadomości.", "info")
    else:
        flash(
            f"Sprawdzono zaległości na dzisiaj — wysłano {sent} powiadomień e-mail.", "success")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/dni-wolne/dodaj", methods=["POST"])
@login_required(role="WFO")
def wfo_add_holiday(user: User):
    d_from_str = request.form.get("date_from", "")
    d_to_str = request.form.get("date_to", "")
    school_raw = request.form.get("school_id", "all")
    holiday_scope = request.form.get("holiday_scope", "whole_school")
    description = request.form.get("description", "").strip() or "Dzień wolny"
    ym = request.form.get("ym", "")

    try:
        d_from = date.fromisoformat(d_from_str)
        d_to = date.fromisoformat(d_to_str) if d_to_str else d_from
    except ValueError:
        flash("Wybierz poprawną datę początkową.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    if d_to < d_from:
        flash("Data końcowa nie może być wcześniejsza niż początkowa.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    if (d_to - d_from).days > 93:
        flash("Jednorazowo można dodać wykluczenie maksymalnie na 93 dni.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    if school_raw == "all":
        school_id = None
        target_classes = None
        target_label = "wszystkich szkół"
    else:
        school_id = safe_int(school_raw)
        sch = db.session.get(School, school_id) if school_id else None
        if not sch:
            flash("Wybierz poprawną placówkę.", "error")
            return redirect(url_for("wfo_dashboard", ym=ym))
        if holiday_scope == "selected_classes":
            target_classes = parse_class_list(request.form.getlist(
                "classes"), request.form.get("extra_classes", ""))
            if not target_classes:
                flash(
                    "Zaznacz przynajmniej jedną klasę lub wpisz ją ręcznie (np. 5B, 5C).", "error")
                return redirect(url_for("wfo_dashboard", ym=ym))
            target_label = f"{sch.name} — klasy: {', '.join(target_classes)}"
        else:
            target_classes = None
            target_label = f"{sch.name} (cała szkoła)"

    added, skipped_dup, _ = add_holidays_bulk(
        d_from=d_from,
        d_to=d_to,
        school_id=school_id,
        target_classes=target_classes,
        description=description,
        created_by=f"WFO ({user.email})",
        allow_exceptions=True,
    )

    msg = f"Zapisano {added} wykluczeń ({description}) dla: {target_label}."
    if not can_modify_meal(d_from):
        msg += " (Zastosowano tryb wyjątku WFO — opłaty zostaną automatycznie przeliczone jako nadpłata)."
    if skipped_dup:
        msg += f" Pominięto duplikaty: {skipped_dup}."
    flash(msg, "success")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/dni-wolne/usun", methods=["POST"])
@login_required(role="WFO")
def wfo_delete_holiday(user: User):
    holiday_id = safe_int(request.form.get("holiday_id", 0))
    ym = request.form.get("ym", "")
    holiday = db.session.get(SchoolHoliday, holiday_id) if holiday_id else None
    if holiday:
        db.session.delete(holiday)
        db.session.commit()
        flash("Usunięto dzień wolny / wyjątek.", "info")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/zapisz-wplate", methods=["POST"])
@login_required(role="WFO")
def wfo_save_payment(user: User):
    parent_id = safe_int(request.form.get("parent_id", 0))
    ym = request.form.get("ym", "")
    year, month = parse_ym(ym)

    parent = User.query.filter_by(id=parent_id, role="RD").first()
    if not parent:
        flash("Nie znaleziono konta rodzica.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    amount = safe_float(request.form.get("paid_amount", ""))
    if amount is None or amount < 0:
        flash("Nieprawidłowa kwota wpłaty (wpisz liczbę większą lub równą 0.00).", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    pay_rec = ParentMonthlyPayment.query.filter_by(
        parent_id=parent.id, year=year, month=month).first()
    if not pay_rec:
        pay_rec = ParentMonthlyPayment(
            parent_id=parent.id, year=year, month=month, paid_amount=amount)
        db.session.add(pay_rec)
    else:
        pay_rec.paid_amount = amount

    db.session.commit()
    flash(
        f"Zapisano wpłatę {amount:.2f} zł za miesiąc {POLISH_MONTHS[month]} {year}.", "success")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/ustawienia", methods=["POST"])
@login_required(role="WFO")
def wfo_settings(user: User):
    ym = request.form.get("ym", "")
    year, month = parse_ym(ym)
    setting = Setting.query.first()

    new_price = safe_float(request.form.get("meal_price", ""))
    if new_price is None or new_price <= 0:
        flash("Cena obiadu musi być liczbą większą od 0.", "error")
        return redirect(url_for("wfo_dashboard", ym=ym))

    setting.default_meal_price = new_price
    setting.bank_account = request.form.get("bank_account", "").strip()

    rate = MonthlyRate.query.filter_by(year=year, month=month).first()
    if not rate:
        db.session.add(MonthlyRate(
            year=year, month=month, meal_price=new_price))
    else:
        rate.meal_price = new_price

    db.session.commit()
    flash(
        f"Zapisano cenę {new_price:.2f} zł/obiad dla miesiąca {POLISH_MONTHS[month]} {year} oraz kolejnych.", "success")
    return redirect(url_for("wfo_dashboard", ym=ym))


@app.route("/wfo/wyslij-rozliczenia", methods=["POST"])
@login_required(role="WFO")
def wfo_send_billing(user: User):
    ym = request.form.get("ym", "")
    year, month = parse_ym(ym)
    global_h, school_h, class_h = build_holidays_lookup()
    pay_link = f"{APP_BASE_URL.rstrip('/')}/login"
    sent_count = 0

    for parent in User.query.filter_by(role="RD", is_verified=True).all():
        if not parent.children:
            continue
        ledger = calculate_parent_ledger(
            parent, year, month, global_h, school_h, class_h)

        next_lines = []
        for item in ledger["next_children_details"]:
            next_lines.append(
                f"  • {item['child'].full_name} ({item['child'].school.name}, kl. {item['child'].school_class}): "
                f"{item['count']} obiadów x {ledger['next_price']:.2f} zł = {item['cost']:.2f} zł\n"
                f"    Zaplanowane dni: {item['dates_str']}"
            )

        body = (
            f"Dzień dobry,\n\n"
            f"Przesyłamy podsumowanie obiadów za miesiąc {POLISH_MONTHS[month]} {year} "
            f"oraz rozliczenie na kolejny miesiąc ({ledger['next_month_name']}):\n\n"
            f"1. PODSUMOWANIE — {POLISH_MONTHS[month].upper()} {year}:\n"
            f"   • Środki dostępne w tym miesiącu: {ledger['available_current']:.2f} zł\n"
            f"   • Wykorzystane obiady ({ledger['eaten_count_current']} szt. x {ledger['price_current']:.2f} zł): {ledger['eaten_cost_current']:.2f} zł\n"
            f"   • Nadpłata / saldo przechodzące dalej: {ledger['end_balance']:.2f} zł\n\n"
            f"2. PLANOWANE OBIADY — {ledger['next_month_name'].upper()}:\n"
            + "\n".join(next_lines)
            + f"\n   • Łączna wartość obiadów w miesiącu {ledger['next_month_name']}: {ledger['next_planned_cost']:.2f} zł\n\n"
            f"==================================================\n"
            f"KWOTA DO ZAPŁATY (po odliczeniu nadpłaty): {ledger['to_pay_next']:.2f} zł\n"
            f"Opłać online w panelu rodzica: {pay_link}\n"
            f"Termin płatności: do 3. dnia miesiąca (od 4. dnia przy braku wpłaty obiady są automatycznie blokowane).\n"
            f"==================================================\n"
        )
        send_email(
            parent.email,
            f"Rozliczenie obiadów ({POLISH_MONTHS[month]} {year}) i płatność za {ledger['next_month_name']}",
            body,
        )
        sent_count += 1

    flash(f"Wysłano rozliczenia dla {sent_count} rodziców.", "success")
    return redirect(url_for("wfo_dashboard", ym=ym))


def init_db():
    with app.app_context():
        db.create_all()
        if not Setting.query.first():
            db.session.add(Setting())
        if DEBUG_MODE and not School.query.first():
            sp1 = School(name="Szkoła Podstawowa nr 1",
                         address="ul. Szkolna 1")
            sp2 = School(name="Szkoła Podstawowa nr 2",
                         address="ul. Słoneczna 12")
            db.session.add_all([sp1, sp2])
        if not User.query.filter_by(role="WFO").first():
            if DEBUG_MODE:
                admin_email = os.environ.get(
                    "ADMIN_EMAIL", "admin@zajazd.pl").strip().lower()
                admin_password = os.environ.get("ADMIN_PASSWORD", "admin123")
            else:
                admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
                admin_password = os.environ.get("ADMIN_PASSWORD", "")

            if admin_email and admin_password:
                if not DEBUG_MODE and len(admin_password) < 8:
                    raise RuntimeError(
                        "ADMIN_PASSWORD na produkcji musi mieć min. 8 znaków!")
                db.session.add(User(
                    email=admin_email,
                    password_hash=generate_password_hash(admin_password),
                    role="WFO",
                    is_verified=True,
                    rodo_accepted_at=datetime.utcnow(),
                ))
            elif not DEBUG_MODE:
                print(
                    "[UWAGA] Brak konta WFO — ustaw ADMIN_EMAIL i ADMIN_PASSWORD przed pierwszym uruchomieniem.")
        db.session.commit()


init_db()

if __name__ == "__main__":
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not DEBUG_MODE:
        threading.Thread(target=background_reminder_worker,
                         daemon=True).start()
    app.run(debug=DEBUG_MODE)
