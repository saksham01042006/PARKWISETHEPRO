"""ParkWise MySQL data layer aligned with database.sql (MySQL 8.0+)."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import os
import re
import uuid

import mysql.connector
from mysql.connector import errors as mysql_errors

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

IST = timezone(timedelta(hours=5, minutes=30))
GST_RATE = Decimal("0.05")
PAYMENT_METHODS = {"cash", "card", "upi"}
VEHICLE_TYPES = {"car", "bike", "ev"}
MIN_MINUTES = 15
MAX_MINUTES = 24 * 60
MAX_DAYS_AHEAD = 90


class BookingError(Exception):
    status_code = 400

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code


class NotFound(BookingError):
    status_code = 404


class SlotTaken(BookingError):
    status_code = 409


def now_ist():
    return datetime.now(IST).replace(tzinfo=None, microsecond=0)


def _db_config():
    """Read connection settings from environment/.env; never hard-code passwords."""
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "3306")),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": os.getenv("DB_NAME", "parkwise"),
        "charset": "utf8mb4",
        "connection_timeout": int(os.getenv("DB_TIMEOUT", "8")),
        "autocommit": False,
    }


@contextmanager
def read_cursor():
    conn = mysql.connector.connect(**_db_config())
    cur = None
    try:
        cur = conn.cursor(dictionary=True, buffered=True)
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@contextmanager
def transaction():
    conn = mysql.connector.connect(**_db_config())
    cur = None
    try:
        conn.start_transaction(isolation_level="READ COMMITTED")
        cur = conn.cursor(dictionary=True, buffered=True)
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def ping():
    with read_cursor() as cur:
        cur.execute("SELECT DATABASE() AS db_name, 1 AS ok")
        row = cur.fetchone()
        if row["db_name"] != _db_config()["database"]:
            raise RuntimeError("Connected to an unexpected database")
        return row["ok"] == 1


def diagnose():
    """Return schema diagnostics useful for /api/health and local setup."""
    required = {
        "users": {"user_id", "name", "email", "phone", "password_hash", "role"},
        "vehicles": {"vehicle_id", "user_id", "vehicle_number", "vehicle_type"},
        "parking_lots": {"lot_id", "lot_name", "location", "opening_time", "closing_time"},
        "zones": {"zone_id", "lot_id", "zone_name"},
        "parking_slots": {"slot_id", "zone_id", "slot_number", "slot_type", "is_ev", "is_active", "price_per_hour"},
        "bookings": {"booking_id", "user_id", "vehicle_id", "slot_id", "start_ts", "end_ts", "base_amount", "gst_amount", "total_amount", "status"},
        "payments": {"payment_id", "booking_id", "amount", "payment_method", "payment_status", "payment_date"},
    }
    with read_cursor() as cur:
        cur.execute("SELECT DATABASE() AS db_name")
        db_name = cur.fetchone()["db_name"]
        missing = {}
        for table, expected in required.items():
            cur.execute("SHOW COLUMNS FROM `" + table + "`")
            actual = {r["Field"] for r in cur.fetchall()}
            absent = sorted(expected - actual)
            if absent:
                missing[table] = absent
        cur.execute("SELECT COUNT(*) AS n FROM parking_slots")
        slots = int(cur.fetchone()["n"])
        cur.execute("SELECT COUNT(*) AS n FROM parking_lots")
        lots = int(cur.fetchone()["n"])
    return {"database": db_name, "schema_ok": not missing, "missing_columns": missing,
            "slot_count": slots, "lot_count": lots}


def _money(value):
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _iso(value):
    return value.isoformat(timespec="seconds") if value else None


def normalize_plate(raw):
    plate = re.sub(r"[\s-]+", "", str(raw or "")).upper()
    if not re.fullmatch(r"[A-Z0-9]{4,15}", plate):
        raise BookingError("Enter a valid vehicle number (letters and digits only)")
    return plate


def _slot_price(slot_type, stored_price=None):
    value = _q(stored_price)
    if value > 0:
        return value
    return Decimal("30.00") if slot_type == "car" else Decimal("15.00")


def _zone_label(zone_name):
    text = str(zone_name or "General")
    match = re.search(r"zone\s*([a-z])", text, re.I)
    return f"Zone {match.group(1).upper()}" if match else text


def _within_operating_hours(start, end, opening, closing):
    if isinstance(opening, timedelta):
        opening = (datetime.min + opening).time()
    if isinstance(closing, timedelta):
        closing = (datetime.min + closing).time()
    if isinstance(opening, str):
        opening = datetime.strptime(opening, "%H:%M:%S").time()
    if isinstance(closing, str):
        closing = datetime.strptime(closing, "%H:%M:%S").time()
    opens = datetime.combine(start.date(), opening)
    closes = datetime.combine(start.date(), closing)
    if closing <= opening:
        closes += timedelta(days=1)
        if start < opens:
            opens -= timedelta(days=1)
            closes -= timedelta(days=1)
    return start >= opens and end <= closes


def _booking_window(row):
    return row["start_ts"], row["end_ts"]


def ensure_vit_inventory():
    """Idempotently provision the 16-space VIT Bibwewadi parking inventory (four slots per zone).

    Older local databases may still contain only A1-A4 and B1-B4. Keeping
    this repair in the data layer means both the live map and Find Slot read
    the same real, bookable rows without requiring a separate manual SQL run.
    Existing slot IDs and bookings are never replaced or deleted.
    """
    with transaction() as cur:
        cur.execute(
            "SELECT lot_id FROM parking_lots WHERE LOWER(lot_name)=LOWER(%s) ORDER BY lot_id LIMIT 1",
            ("VIT Parking",),
        )
        lot = cur.fetchone()
        if lot:
            lot_id = int(lot["lot_id"])
        else:
            cur.execute(
                "INSERT INTO parking_lots (lot_name, location, opening_time, closing_time) VALUES (%s,%s,%s,%s)",
                ("VIT Parking", "VIT Pune, Bibwewadi, Pune", "06:00:00", "23:00:00"),
            )
            lot_id = int(cur.lastrowid)

        zone_names = {
            "A": "Zone A (Ground Floor)",
            "B": "Zone B (Bike Deck)",
            "C": "Zone C (EV Charging Bay)",
            "D": "Zone D (Bike Bay)",
        }
        zone_ids = {}
        for letter, zone_name in zone_names.items():
            cur.execute(
                "SELECT zone_id FROM zones WHERE lot_id=%s AND zone_name=%s LIMIT 1",
                (lot_id, zone_name),
            )
            row = cur.fetchone()
            if row:
                zone_ids[letter] = int(row["zone_id"])
            else:
                # Reuse a legacy zone with the same letter where possible.
                cur.execute(
                    "SELECT zone_id FROM zones WHERE lot_id=%s AND LOWER(zone_name) LIKE %s ORDER BY zone_id LIMIT 1",
                    (lot_id, f"zone {letter.lower()}%"),
                )
                row = cur.fetchone()
                if row:
                    zone_ids[letter] = int(row["zone_id"])
                    cur.execute("UPDATE zones SET zone_name=%s WHERE zone_id=%s", (zone_name, zone_ids[letter]))
                else:
                    cur.execute("INSERT INTO zones (lot_id, zone_name) VALUES (%s,%s)", (lot_id, zone_name))
                    zone_ids[letter] = int(cur.lastrowid)

        inventory = []
        inventory.extend(("A", f"A{i}", "car", 0, 35.00 if i == 4 else 30.00) for i in range(1, 5))
        inventory.extend(("B", f"B{i}", "bike", 0, 15.00) for i in range(1, 5))
        inventory.extend(("C", f"C{i}", "car", 1, 55.00) for i in range(1, 5))
        inventory.extend(("D", f"D{i}", "bike", 0, 15.00) for i in range(1, 5))
        for letter, number, slot_type, is_ev, price in inventory:
            cur.execute(
                "SELECT slot_id FROM parking_slots WHERE zone_id=%s AND UPPER(slot_number)=UPPER(%s) LIMIT 1",
                (zone_ids[letter], number),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE parking_slots SET slot_type=%s, is_ev=%s, is_active=1, price_per_hour=%s WHERE slot_id=%s",
                    (slot_type, is_ev, price, row["slot_id"]),
                )
            else:
                cur.execute(
                    "INSERT INTO parking_slots (zone_id, slot_number, slot_type, is_ev, is_active, price_per_hour) VALUES (%s,%s,%s,%s,1,%s)",
                    (zone_ids[letter], number, slot_type, is_ev, price),
                )

        # Keep the public inventory to exactly four spaces in every zone.
        # Historical rows are retained for booking foreign keys but hidden/inactive.
        for letter in ("A", "B", "C", "D"):
            cur.execute(
                "UPDATE parking_slots SET is_active=0 WHERE zone_id=%s AND UPPER(slot_number) REGEXP %s AND CAST(SUBSTRING(UPPER(slot_number), 2) AS UNSIGNED) > 4",
                (zone_ids[letter], f"^{letter}[0-9]+$"),
            )


def list_slots(lot_name=None, vehicle_type=None, start=None, end=None, zone=None, zone_id=None):
    ensure_vit_inventory()
    if vehicle_type not in (None, "car", "bike", "ev"):
        raise BookingError("vehicle_type must be 'car', 'bike' or 'ev'")
    start = start or now_ist()
    end = end or start + timedelta(minutes=1)
    if end <= start:
        raise BookingError("End time must be after start time")

    sql = """SELECT s.slot_id, s.slot_number, s.slot_type, s.is_ev, s.is_active,
                    s.price_per_hour, z.zone_id, z.zone_name, l.lot_id, l.lot_name,
                    l.location AS address, l.opening_time, l.closing_time,
                    EXISTS (
                        SELECT 1 FROM bookings b
                        WHERE b.slot_id = s.slot_id
                          AND b.status = 'booked'
                          AND b.start_ts < %s AND b.end_ts > %s
                    ) AS is_occupied
             FROM parking_slots s
             JOIN zones z ON z.zone_id=s.zone_id
             JOIN parking_lots l ON l.lot_id=z.lot_id
             WHERE s.is_active=1"""
    params = [end, start]
    if lot_name:
        # Accept the canonical VIT Parking name or its Bibwewadi campus label.
        campus_query = str(lot_name).strip()
        sql += " AND (LOWER(l.lot_name)=LOWER(%s) OR LOWER(l.location) LIKE LOWER(%s) OR LOWER(l.lot_name) LIKE LOWER(%s))"
        params.extend((campus_query, f"%{campus_query}%", f"%{campus_query}%"))
    if vehicle_type == "ev":
        sql += " AND s.is_ev=1"
    elif vehicle_type:
        sql += " AND s.slot_type=%s"; params.append(vehicle_type)
        if vehicle_type == "car":
            sql += " AND s.is_ev=0"
    if zone_id and str(zone_id).lower() != "all":
        try:
            zid = int(zone_id)
        except ValueError:
            raise BookingError("zone_id must be a number")
        if zid <= 0:
            raise BookingError("zone_id must be a positive number.")
        sql += " AND z.zone_id=%s"; params.append(zid)
    elif zone and str(zone).lower() != "all":
        ztext = str(zone).strip().lower()
        if not any(ztext == f"zone {letter}" for letter in "abcd"):
            raise BookingError(f"Invalid zone '{zone}'. Supported zones: Zone A, Zone B, Zone C, Zone D.")
        sql += " AND LOWER(z.zone_name) LIKE %s"; params.append("%" + ztext + "%")
    sql += " ORDER BY l.lot_id, z.zone_id, s.slot_number"

    with read_cursor() as cur:
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        slot_ids = [r["slot_id"] for r in rows]
        amenities_by_slot = {}
        if slot_ids:
            placeholders = ",".join(["%s"] * len(slot_ids))
            cur.execute(
                "SELECT sa.slot_id, a.name FROM slot_amenities sa "
                "JOIN amenities a ON a.amenity_id=sa.amenity_id "
                f"WHERE sa.slot_id IN ({placeholders})",
                tuple(slot_ids),
            )
            for item in cur.fetchall():
                amenities_by_slot.setdefault(item["slot_id"], []).append(item["name"])

    result = []
    for r in rows:
        occupied = bool(r["is_occupied"])
        within_hours = _within_operating_hours(start, end, r["opening_time"], r["closing_time"])
        available = not occupied and within_hours
        result.append({
            "slot_id": r["slot_id"], "slot_number": r["slot_number"], "slot_type": r["slot_type"],
            "status": "occupied" if occupied else ("available" if within_hours else "closed"),
            "available": available,
            "unavailable_reason": None if available else ("This lot is closed during the selected time" if not within_hours else "This slot is booked"),
            "price_per_hour": _money(_slot_price(r["slot_type"], r["price_per_hour"])),
            "zone": _zone_label(r["zone_name"]), "zone_id": r["zone_id"], "lot_id": r["lot_id"],
            "lot_name": r["lot_name"], "address": r["address"],
            "amenities": amenities_by_slot.get(r["slot_id"], []), "is_ev": bool(r["is_ev"]),
        })
    return result


def _vehicle_for_booking(cur, user_id, plate, slot_type):
    cur.execute("SELECT vehicle_id, user_id, vehicle_type FROM vehicles WHERE vehicle_number=%s", (plate,))
    row = cur.fetchone()
    if row:
        if row["user_id"] != user_id:
            raise BookingError("This vehicle number is registered to another account", 403)
        if row["vehicle_type"] != slot_type:
            raise BookingError(f"{plate} is a {row['vehicle_type']} and cannot use a {slot_type} bay")
        return row["vehicle_id"]
    cur.execute("INSERT INTO vehicles (user_id, vehicle_number, vehicle_type, vehicle_model) VALUES (%s,%s,%s,%s)",
                (user_id, plate, slot_type, "Standard Vehicle"))
    return cur.lastrowid


def _booking_select(cur, booking_id):
    cur.execute("""SELECT b.*, s.slot_number, s.slot_type, s.price_per_hour, z.zone_id, z.zone_name,
                          l.lot_name, l.location AS address, v.vehicle_number
                   FROM bookings b JOIN parking_slots s ON s.slot_id=b.slot_id
                   JOIN zones z ON z.zone_id=s.zone_id JOIN parking_lots l ON l.lot_id=z.lot_id
                   LEFT JOIN vehicles v ON v.vehicle_id=b.vehicle_id WHERE b.booking_id=%s""", (booking_id,))
    r = cur.fetchone()
    if not r:
        raise NotFound("Booking not found")
    cur.execute("SELECT payment_method, payment_status, amount FROM payments WHERE booking_id=%s ORDER BY payment_id", (booking_id,))
    payments = cur.fetchall()
    total = sum((_q(p["amount"]) for p in payments if p["payment_status"] != "failed"), Decimal("0.00"))
    last = payments[-1] if payments else {}
    start, end = r["start_ts"], r["end_ts"]
    return {
        "booking_id": r["booking_id"], "user_id": r["user_id"], "slot_id": r["slot_id"],
        "slot_number": r["slot_number"], "slot_type": r["slot_type"], "lot_name": r["lot_name"],
        "address": r["address"], "zone": _zone_label(r["zone_name"]), "zone_id": r["zone_id"],
        "vehicle_number": r["vehicle_number"] or "N/A", "start": _iso(start), "end": _iso(end),
        "booking_date": start.date().isoformat(), "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"), "duration_hours": round((end-start).total_seconds()/3600, 2),
        "price_per_hour": _money(_slot_price(r["slot_type"], r["price_per_hour"])),
        "base_amount": _money(r["base_amount"]), "gst_amount": _money(r["gst_amount"]),
        "total_amount": _money(total if total else r["total_amount"]), "status": r["status"],
        "is_active": r["status"] == "booked" and end > now_ist(),
        "payment_method": last.get("payment_method", "upi"), "payment_status": last.get("payment_status", "pending"),
        "payment_reference": None, "booking_reference": f"PW-{r['booking_id']}",
        "created_at": _iso(r["created_at"]),
    }


def _insert_payment(cur, booking_id, amount, method, now):
    cur.execute("INSERT INTO payments (booking_id, amount, payment_method, payment_status, payment_date) VALUES (%s,%s,%s,'pending',%s)",
                (booking_id, amount, method, now))


def create_booking(user_id, vehicle_number, slot_id, start_ts, minutes, payment_method):
    if payment_method not in PAYMENT_METHODS:
        raise BookingError("payment_method must be cash, card or upi")
    if not MIN_MINUTES <= minutes <= MAX_MINUTES:
        raise BookingError("Duration must be between 15 minutes and 24 hours")
    plate = normalize_plate(vehicle_number)
    end_ts = start_ts + timedelta(minutes=minutes)
    now = now_ist()
    if start_ts < now:
        raise BookingError("That time has already passed - choose a future start time")
    if start_ts > now + timedelta(days=MAX_DAYS_AHEAD):
        raise BookingError(f"Bookings can be made up to {MAX_DAYS_AHEAD} days ahead")

    try:
        with transaction() as cur:
            cur.execute("""SELECT s.slot_id, s.slot_type, s.is_ev, s.is_active, s.price_per_hour,
                                  l.opening_time, l.closing_time
                           FROM parking_slots s JOIN zones z ON z.zone_id=s.zone_id
                           JOIN parking_lots l ON l.lot_id=z.lot_id
                           WHERE s.slot_id=%s FOR UPDATE""", (slot_id,))
            slot = cur.fetchone()
            if not slot or not slot["is_active"]:
                raise NotFound("Parking slot not found or inactive")
            if not _within_operating_hours(start_ts, end_ts, slot["opening_time"], slot["closing_time"]):
                raise BookingError("The booking must fit within the parking lot operating hours")
            cur.execute("SELECT user_id FROM users WHERE user_id=%s", (user_id,))
            if not cur.fetchone():
                raise NotFound("User not found")
            vehicle_id = _vehicle_for_booking(cur, user_id, plate, slot["slot_type"])
            cur.execute("SELECT booking_id FROM bookings WHERE slot_id=%s AND status='booked' AND start_ts < %s AND end_ts > %s FOR UPDATE", (slot_id, end_ts, start_ts))
            if cur.fetchone():
                raise SlotTaken("Slot is already booked for the selected time")
            base = _q(_slot_price(slot["slot_type"], slot["price_per_hour"]) * Decimal(minutes) / Decimal(60))
            # Calculate GST in Python instead of calling a MySQL stored function.
            # This keeps checkout working even if optional DB routines were not imported.
            gst = _q(base * GST_RATE)
            total = base + gst
            cur.execute("""INSERT INTO bookings (user_id, vehicle_id, slot_id, start_ts, end_ts,
                           base_amount, gst_amount, total_amount, status)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'booked')""",
                        (user_id, vehicle_id, slot_id, start_ts, end_ts, base, gst, total))
            booking_id = cur.lastrowid
            _insert_payment(cur, booking_id, total, payment_method, now)
            return _booking_select(cur, booking_id)
    except mysql_errors.Error as err:
        if getattr(err, "errno", None) == 1644:
            raise SlotTaken(getattr(err, "msg", "Booking rejected"))
        raise


def _locked_booking(cur, booking_id):
    cur.execute("SELECT * FROM bookings WHERE booking_id=%s FOR UPDATE", (booking_id,))
    row = cur.fetchone()
    if not row:
        raise NotFound("Booking not found")
    return row


def cancel_booking(booking_id, user_id=None):
    with transaction() as cur:
        b = _locked_booking(cur, booking_id)
        if user_id is not None and b["user_id"] != user_id:
            raise NotFound("Booking not found")
        if b["status"] != "booked":
            raise BookingError(f"This booking is {b['status']} and cannot be cancelled")
        if b["end_ts"] <= now_ist():
            raise BookingError("This session has already ended and cannot be cancelled")
        cur.execute("UPDATE bookings SET status='cancelled' WHERE booking_id=%s", (booking_id,))
        cur.execute("UPDATE payments SET payment_status='cancelled' WHERE booking_id=%s AND payment_status='pending'", (booking_id,))
        return {"booking_id": booking_id, "status": "cancelled", "payment_status": "cancelled", "refund_amount": 0,
                "message": f"Booking #{booking_id} cancelled. No refund was processed; ParkWise is using demo payments."}


def extend_booking(booking_id, extra_minutes, user_id=None, payment_method=None):
    if not MIN_MINUTES <= extra_minutes <= 12 * 60:
        raise BookingError("Extension must be between 15 minutes and 12 hours")
    if payment_method is not None and payment_method not in PAYMENT_METHODS:
        raise BookingError("payment_method must be cash, card or upi")
    with transaction() as cur:
        b = _locked_booking(cur, booking_id)
        if user_id is not None and b["user_id"] != user_id:
            raise NotFound("Booking not found")
        if b["status"] != "booked" or b["end_ts"] <= now_ist():
            raise BookingError("This booking is no longer active and cannot be extended")
        new_end = b["end_ts"] + timedelta(minutes=extra_minutes)
        cur.execute("""SELECT l.opening_time, l.closing_time FROM parking_slots s
                       JOIN zones z ON z.zone_id=s.zone_id JOIN parking_lots l ON l.lot_id=z.lot_id
                       WHERE s.slot_id=%s""", (b["slot_id"],))
        lot = cur.fetchone()
        if not lot or not _within_operating_hours(b["start_ts"], new_end, lot["opening_time"], lot["closing_time"]):
            raise BookingError("The extension must end within the parking lot operating hours")
        cur.execute("SELECT booking_id FROM bookings WHERE slot_id=%s AND status='booked' AND booking_id<>%s AND start_ts < %s AND end_ts > %s FOR UPDATE",
                    (b["slot_id"], booking_id, new_end, b["end_ts"]))
        if cur.fetchone():
            raise SlotTaken("Cannot extend - the slot is booked by someone else right after this session")
        cur.execute("SELECT s.slot_type, s.price_per_hour FROM parking_slots s WHERE s.slot_id=%s", (b["slot_id"],))
        slot = cur.fetchone()
        base = _q(_slot_price(slot["slot_type"], slot["price_per_hour"]) * Decimal(extra_minutes) / Decimal(60))
        gst = _q(base * GST_RATE)
        total = base + gst
        cur.execute("UPDATE bookings SET end_ts=%s, base_amount=base_amount+%s, gst_amount=gst_amount+%s, total_amount=total_amount+%s WHERE booking_id=%s",
                    (new_end, base, gst, total, booking_id))
        cur.execute("SELECT payment_method FROM payments WHERE booking_id=%s ORDER BY payment_id LIMIT 1", (booking_id,))
        previous = cur.fetchone()
        _insert_payment(cur, booking_id, total, payment_method or (previous["payment_method"] if previous else "upi"), now_ist())
        cur.execute("INSERT INTO booking_extensions (booking_id, extra_minutes, old_end_ts, new_end_ts, extra_amount) VALUES (%s,%s,%s,%s,%s)",
                    (booking_id, extra_minutes, b["end_ts"], new_end, total))
        return _booking_select(cur, booking_id)


def complete_expired_bookings():
    with transaction() as cur:
        cur.execute("UPDATE bookings SET status='completed' WHERE status='booked' AND end_ts<=%s", (now_ist(),))


def list_bookings(user_id, only_active=False):
    complete_expired_bookings()
    with read_cursor() as cur:
        sql = "SELECT booking_id FROM bookings WHERE user_id=%s"
        if only_active:
            sql += " AND status='booked' AND end_ts>%s"
            cur.execute(sql + " ORDER BY start_ts DESC", (user_id, now_ist()))
        else:
            cur.execute(sql + " ORDER BY start_ts DESC", (user_id,))
        ids = [r["booking_id"] for r in cur.fetchall()]
        return [_booking_select(cur, bid) for bid in ids]


def get_stats():
    complete_expired_bookings()
    now = now_ist()
    with read_cursor() as cur:
        cur.execute("""SELECT l.lot_id, l.lot_name, COUNT(s.slot_id) AS total_slots,
                       SUM(CASE WHEN EXISTS (SELECT 1 FROM bookings b WHERE b.slot_id=s.slot_id
                       AND b.status='booked' AND b.start_ts<=%s AND b.end_ts>%s) THEN 1 ELSE 0 END) AS occupied_slots
                       FROM parking_lots l JOIN zones z ON z.lot_id=l.lot_id
                       LEFT JOIN parking_slots s ON s.zone_id=z.zone_id AND s.is_active=1
                       GROUP BY l.lot_id,l.lot_name ORDER BY l.lot_id""", (now, now))
        lots = []
        for r in cur.fetchall():
            total, occ = int(r["total_slots"] or 0), int(r["occupied_slots"] or 0)
            lots.append({"lot_id": r["lot_id"], "lot_name": r["lot_name"], "total_slots": total,
                         "occupied_slots": occ, "available_slots": total-occ,
                         "occupancy_pct": round(100*occ/total, 1) if total else 0.0})
        cur.execute("""SELECT z.zone_id,z.zone_name,COUNT(s.slot_id) AS total_slots,
                       SUM(CASE WHEN EXISTS (SELECT 1 FROM bookings b WHERE b.slot_id=s.slot_id
                       AND b.status='booked' AND b.start_ts<=%s AND b.end_ts>%s) THEN 1 ELSE 0 END) AS occupied_slots
                       FROM zones z LEFT JOIN parking_slots s ON s.zone_id=z.zone_id AND s.is_active=1
                       GROUP BY z.zone_id,z.zone_name ORDER BY z.zone_id""", (now, now))
        zones = []
        for r in cur.fetchall():
            total, occ = int(r["total_slots"] or 0), int(r["occupied_slots"] or 0)
            zones.append({"zone_name": _zone_label(r["zone_name"]), "total_slots": total,
                          "occupied_slots": occ, "available_slots": total-occ,
                          "occupancy_pct": round(100*occ/total, 1) if total else 0.0})
        cur.execute("SELECT COUNT(*) AS n FROM parking_slots WHERE is_ev=1 AND is_active=1")
        ev_slots = int(cur.fetchone()["n"])
        cur.execute("SELECT DATE(payment_date) AS day,COUNT(*) AS payments,SUM(amount) AS revenue FROM payments WHERE payment_status='completed' AND payment_date >= %s GROUP BY DATE(payment_date) ORDER BY day DESC", (now-timedelta(days=7),))
        revenue = [{"day": r["day"].isoformat(), "payments": int(r["payments"]), "revenue": _money(r["revenue"])} for r in cur.fetchall()]
    total = sum(x["total_slots"] for x in lots)
    occupied = sum(x["occupied_slots"] for x in lots)
    return {"total_slots": total, "occupied_slots": occupied, "available_slots": total-occupied,
            "occupancy_pct": round(100*occupied/total, 1) if total else 0.0, "ev_slots": ev_slots,
            "lots": lots, "zones": zones, "revenue_last_7_days": revenue, "as_of": _iso(now)}


if __name__ == "__main__":
    print("Database diagnostics:", diagnose())
    print("Slots:", len(list_slots()))
    print("Stats:", get_stats()["occupancy_pct"], "% occupied")
