"""
ParkWise - Flask backend.

Routes
  GET  /                 the web page
  GET  /api/health       is the database reachable?
  GET  /api/slots        slots + live status (optionally for a time window)
  POST /api/book         create a booking (race-safe)
  POST /api/cancel       cancel a booking
  POST /api/extend       extend a running/upcoming booking
  GET  /api/bookings     demo user's bookings (?user_id=1&status=active|all)
  GET  /api/stats        occupancy per lot/zone + revenue for the dashboard

All database work lives in database.py. There is deliberately NO silent
fallback to fake data: if MySQL is down you get a clear 503 error.
"""
import logging
import os
import math
from datetime import datetime, timedelta

import mysql.connector
from flask import Flask, jsonify, render_template, request, session, redirect, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps

import database
import sql_logger
from database import BookingError

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "parkwise-local-dev-change-this-secret")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("parkwise")



# --------------------------------------------------------------------------
#  Helpers
# --------------------------------------------------------------------------
def fail(message, status=400):
    return jsonify({"success": False, "message": message}), status


def to_int(value, name):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BookingError(f"{name} must be a whole number")


def to_minutes(hours_value):
    """Hours (e.g. 2 or 1.5) -> whole minutes."""
    try:
        hours = float(hours_value)
        if not math.isfinite(hours):
            raise ValueError
        minutes = round(hours * 60)
    except (TypeError, ValueError, OverflowError):
        raise BookingError("duration_hours must be a number")
    return minutes


def get_demo_user_id(data=None):
    """Return the authenticated user's id; never trust a client-supplied id."""
    user_id = session.get("user_id")
    if not user_id:
        raise BookingError("Please sign in to continue.", 401)
    return int(user_id)


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return fail("Please sign in to continue.", 401)
        return fn(*args, **kwargs)
    return wrapped


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return fail("Please sign in as an administrator.", 401)
        if session.get("role") != "admin":
            return fail("Administrator access is required.", 403)
        return fn(*args, **kwargs)
    return wrapped


def parse_time(text):
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.strptime(str(text).strip().upper(), fmt).time()
        except ValueError:
            continue
    raise BookingError("start_time must look like 14:30")


def parse_start(data):
    """
    Accepts either {"start": "2026-10-20T14:30"} or
    {"booking_date": "2026-10-20", "start_time": "14:30"}.
    Returns a naive datetime in IST.
    """
    if data.get("start"):
        try:
            dt = datetime.fromisoformat(str(data["start"]).replace("Z", "+00:00"))
        except ValueError:
            raise BookingError("start must be an ISO date-time like 2026-10-20T14:30")
        if dt.tzinfo is not None:
            dt = dt.astimezone(database.IST).replace(tzinfo=None)
        return dt

    date_text, time_text = data.get("booking_date"), data.get("start_time")
    if not date_text or not time_text:
        raise BookingError("booking_date and start_time are required")
    try:
        day = datetime.strptime(str(date_text).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise BookingError("booking_date must look like 2026-10-20")
    return datetime.combine(day, parse_time(time_text))


# --------------------------------------------------------------------------
#  Pages
# --------------------------------------------------------------------------
@app.route("/")
def index():
    if not session.get("user_id"):
        return redirect(url_for("login_page"))
    return render_template("index.html", current_user=session.get("name"), user_role=session.get("role"))


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if session.get("user_id"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with database.read_cursor() as cur:
            cur.execute("SELECT user_id, name, email, password_hash, role FROM users WHERE email=%s", (email,))
            user = cur.fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.update(user_id=user["user_id"], name=user["name"], email=user["email"], role=user["role"])
            return redirect(url_for("index"))
        error = "Email or password is incorrect."
    return render_template("auth.html", mode="login", error=error)


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login_page():
    """Separate sign-in entry point; only accounts with role='admin' are accepted."""
    if session.get("user_id") and session.get("role") == "admin":
        return redirect(url_for("admin_dashboard"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        with database.read_cursor() as cur:
            cur.execute(
                "SELECT user_id, name, email, password_hash, role FROM users WHERE email=%s AND role='admin'",
                (email,)
            )
            user = cur.fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session.update(user_id=user["user_id"], name=user["name"],
                           email=user["email"], role="admin")
            return redirect(url_for("admin_dashboard"))
        error = "Administrator email or password is incorrect."
    return render_template("admin_login.html", error=error)


@app.route("/admin")
def admin_dashboard():
    if not session.get("user_id"):
        return redirect(url_for("admin_login_page"))
    if session.get("role") != "admin":
        return redirect(url_for("login_page"))
    return render_template("admin.html", current_user=session.get("name"))


@app.route("/admin/sql-monitor")
def admin_sql_monitor():
    if not session.get("user_id"):
        return redirect(url_for("admin_login_page"))
    if session.get("role") != "admin":
        return redirect(url_for("login_page"))
    return render_template("sql_monitor.html", current_user=session.get("name"))


@app.route("/api/admin/sql-logs")
@admin_required
def admin_sql_logs():
    logs, stats = sql_logger.get_logs(
        query_type=request.args.get("type", "all"),
        status=request.args.get("status", "all"),
        search=request.args.get("search", ""),
        limit=request.args.get("limit", 150),
    )
    return jsonify({"success": True, "logs": logs, "stats": stats})


@app.route("/api/admin/sql-logs/clear", methods=["POST"])
@admin_required
def clear_admin_sql_logs():
    sql_logger.clear_logs()
    return jsonify({"success": True, "message": "SQL query logs cleared."})


@app.route("/api/admin/tables/<table_name>")
@admin_required
def admin_table_data(table_name):
    """Read-only allowlisted table browser. Password hashes are never exposed."""
    queries = {
        "users": "SELECT user_id, name, email, phone, role FROM users ORDER BY user_id",
        "vehicles": "SELECT vehicle_id, user_id, vehicle_number, vehicle_type, vehicle_model FROM vehicles ORDER BY vehicle_id",
        "parking_lots": "SELECT lot_id, lot_name, location, TIME_FORMAT(opening_time, '%H:%i') AS opening_time, TIME_FORMAT(closing_time, '%H:%i') AS closing_time FROM parking_lots WHERE LOWER(lot_name)=LOWER('VIT Parking') ORDER BY lot_id",
        "zones": "SELECT zone_id, lot_id, zone_name FROM zones ORDER BY zone_id",
        "parking_slots": "SELECT slot_id, zone_id, slot_number, CASE WHEN is_ev=1 THEN 'ev' ELSE slot_type END AS slot_type, is_ev, is_active, price_per_hour FROM parking_slots ORDER BY slot_id",
        "amenities": "SELECT amenity_id, name FROM amenities ORDER BY amenity_id",
        "slot_amenities": "SELECT slot_id, amenity_id FROM slot_amenities ORDER BY slot_id, amenity_id",
        "bookings": "SELECT booking_id, user_id, vehicle_id, slot_id, start_ts, end_ts, base_amount, gst_amount, total_amount, status, created_at FROM bookings ORDER BY booking_id DESC",
        "booking_extensions": "SELECT extension_id, booking_id, extra_minutes, old_end_ts, new_end_ts, extra_amount, created_at FROM booking_extensions ORDER BY extension_id DESC",
        "payments": "SELECT payment_id, booking_id, amount, payment_method, payment_status, payment_date FROM payments ORDER BY payment_id DESC",
    }
    if table_name not in queries:
        return fail("Unknown database table.", 404)
    with database.read_cursor() as cur:
        cur.execute(queries[table_name])
        rows = cur.fetchall()
    return jsonify({"success": True, "table": table_name, "count": len(rows), "rows": rows})


@app.route("/register", methods=["GET", "POST"])
def register_page():
    if session.get("user_id"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        if not name or not email or not phone or len(password) < 8:
            error = "Complete all fields. Password must contain at least 8 characters."
        else:
            try:
                # Vehicle details are collected later, when the user confirms a booking.
                with database.transaction() as cur:
                    cur.execute("INSERT INTO users (name,email,phone,password_hash,role) VALUES (%s,%s,%s,%s,'user')",
                                (name, email, phone, generate_password_hash(password)))
                    new_id = cur.lastrowid
                session.clear()
                session.update(user_id=new_id, name=name, email=email, role="user")
                return redirect(url_for("index"))
            except mysql.connector.IntegrityError:
                error = "That email address is already registered. Please sign in or use a different email."
    return render_template("auth.html", mode="register", error=error)


@app.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    return redirect(url_for("login_page"))


@app.route("/api/me")
@login_required
def current_user():
    return jsonify({"success": True, "user": {"id": session["user_id"], "name": session["name"], "email": session["email"], "role": session["role"]}})


@app.route("/api/history")
@login_required
def booking_history():
    user_id = get_demo_user_id()
    records = database.list_bookings(user_id, only_active=False)
    return jsonify({"success": True, "total_bookings": len(records), "bookings": records})


@app.route("/api/admin/overview")
@admin_required
def admin_overview():
    with database.read_cursor() as cur:
        cur.execute("""SELECT u.user_id, u.name, u.email, u.phone, u.role,
                       COUNT(DISTINCT b.booking_id) AS total_bookings,
                       COALESCE(SUM(CASE WHEN b.status='booked' THEN 1 ELSE 0 END),0) AS active_bookings
                       FROM users u LEFT JOIN bookings b ON b.user_id=u.user_id
                       GROUP BY u.user_id,u.name,u.email,u.phone,u.role ORDER BY u.user_id DESC""")
        users = cur.fetchall()
        cur.execute("SELECT COUNT(*) AS total_users FROM users")
        total_users = cur.fetchone()["total_users"]
        cur.execute("SELECT COUNT(*) AS total_bookings FROM bookings")
        total_bookings = cur.fetchone()["total_bookings"]
    return jsonify({"success": True, "total_users": total_users, "total_bookings": total_bookings, "users": users})


@app.route("/api/health")
def health():
    # Include schema checks so an SQL/schema mismatch is visible immediately.
    details = database.diagnose()
    if not details.get("schema_ok"):
        return jsonify({"success": False, "database": "connected", **details}), 503
    return jsonify({"success": True, "database": "connected", **details})


# --------------------------------------------------------------------------
#  Slots
# --------------------------------------------------------------------------
@app.route("/api/slots", methods=["GET"])
@login_required
def get_slots():
    location = request.args.get("location", "all")
    vehicle_type = request.args.get("vehicle_type", "all")
    zone = request.args.get("zone")
    zone_id = request.args.get("zone_id")

    start = end = None
    if request.args.get("booking_date") and request.args.get("start_time"):
        start = parse_start(request.args)
        hours = request.args.get("duration_hours", 1)
        end = start + timedelta(minutes=to_minutes(hours))

    slots = database.list_slots(
        lot_name=None if location.lower() == "all" else location,
        vehicle_type=None if vehicle_type.lower() == "all" else vehicle_type.lower(),
        start=start,
        end=end,
        zone=zone,
        zone_id=zone_id,
    )
    return jsonify({"success": True, "slots": slots})


# --------------------------------------------------------------------------
#  Bookings
# --------------------------------------------------------------------------
@app.route("/api/book", methods=["POST"])
@login_required
def book_slot():
    data = request.get_json(silent=True) or {}

    if not data.get("slot_id"):
        raise BookingError("slot_id is required")
    if not data.get("vehicle_number"):
        raise BookingError("vehicle_number is required")

    booking = database.create_booking(
        user_id=get_demo_user_id(data),
        vehicle_number=data["vehicle_number"],
        slot_id=to_int(data["slot_id"], "slot_id"),
        start_ts=parse_start(data),
        minutes=to_minutes(data.get("duration_hours", data.get("hours", 2))),
        payment_method=str(data.get("payment_method", "upi")).lower(),
    )
    payload = {
        "success": True,
        "message": "Booking confirmed successfully!",
        "amount": booking["total_amount"],  # includes 5% GST
        **booking,
    }
    return jsonify(payload), 201


@app.route("/api/cancel", methods=["POST"])
@login_required
def cancel_booking():
    data = request.get_json(silent=True) or {}
    if not data.get("booking_id"):
        raise BookingError("booking_id is required")

    result = database.cancel_booking(
        booking_id=to_int(data["booking_id"], "booking_id"),
        user_id=get_demo_user_id(data),
    )
    return jsonify({"success": True, "message": "Booking cancelled successfully!", **result})


@app.route("/api/extend", methods=["POST"])
@login_required
def extend_booking():
    data = request.get_json(silent=True) or {}
    if not data.get("booking_id"):
        raise BookingError("booking_id is required")

    if data.get("extra_minutes") is not None:
        extra_minutes = to_int(data["extra_minutes"], "extra_minutes")
    elif data.get("minutes") is not None:
        extra_minutes = to_int(data["minutes"], "minutes")
    elif data.get("extra_hours") is not None:
        extra_minutes = to_minutes(data["extra_hours"])
    else:
        raise BookingError("extra_minutes is required")

    booking = database.extend_booking(
        booking_id=to_int(data["booking_id"], "booking_id"),
        extra_minutes=extra_minutes,
        user_id=get_demo_user_id(data),
        payment_method=str(data["payment_method"]).lower() if data.get("payment_method") else None,
    )
    return jsonify({"success": True, "message": "Booking extended successfully!", **booking})


@app.route("/api/bookings", methods=["GET"])
@login_required
def my_bookings():
    user_id = get_demo_user_id()
    status = request.args.get("status", "all").lower()
    if status not in {"all", "active"}:
        raise BookingError("status must be 'all' or 'active'")
    only_active = status == "active"
    bookings = database.list_bookings(user_id, only_active=only_active)
    return jsonify({"success": True, "bookings": bookings})


# --------------------------------------------------------------------------
#  Dashboard
# --------------------------------------------------------------------------
@app.route("/api/stats", methods=["GET"])
@login_required
def stats():
    return jsonify({"success": True, **database.get_stats()})


# --------------------------------------------------------------------------
#  Error handling - always JSON for the API
# --------------------------------------------------------------------------
@app.errorhandler(BookingError)
def handle_booking_error(err):
    return fail(err.message, err.status_code)


@app.errorhandler(mysql.connector.Error)
def handle_db_error(err):
    log.exception("Database error: %s", err)
    connection_problem = isinstance(
        err,
        (
            mysql.connector.errors.InterfaceError,
            mysql.connector.errors.OperationalError,
            mysql.connector.errors.PoolError,
        ),
    ) or getattr(err, "errno", None) in {1045, 1049, 2002, 2003, 2006, 2013}
    if connection_problem:
        return fail(
            "Cannot reach the database. Check that MySQL is running and the "
            "DB_HOST / DB_USER / DB_PASSWORD / DB_NAME settings are correct.",
            503,
        )
    # This is a local classroom project. Give useful SQL diagnostics in local
    # development; production deployments should keep detailed errors private.
    if app.config.get("DEBUG") or os.environ.get("FLASK_DEBUG") == "1" or os.environ.get("PARKWISE_SHOW_DB_ERRORS") == "1":
        return fail(f"Database error: {getattr(err, 'msg', str(err))}", 500)
    return fail("A database error occurred. Check the Flask terminal for the SQL traceback.", 500)


@app.errorhandler(Exception)
def handle_unexpected(err):
    if isinstance(err, HTTPException):
        return err
    log.exception("Unhandled error")
    return fail("Something went wrong on the server.", 500)


# --------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"ParkWise Smart Parking Server running at http://{host}:{port}")
    app.run(debug=debug, host=host, port=port)
