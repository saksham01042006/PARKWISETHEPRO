# ParkWise — CO3 and CO4 DBMS Implementation Guide

## Compatibility note
ParkWise is a Flask + MySQL 8.0 application. MySQL does not execute Oracle PL/SQL syntax. The project therefore implements procedural database logic using MySQL stored functions, stored procedures, triggers and transactional SQL. `ORACLE_PLSQL_REFERENCE.sql` is provided separately only if the evaluator explicitly asks to see Oracle PL/SQL syntax; it is not run by the Flask application.

## CO3 — SQL and procedural SQL

### Stored function used by the application
`fn_parking_total(base_amount)` calculates the total including 5% GST. The Flask booking transaction calls it before inserting the booking and payment rows. Example: `SELECT fn_parking_total(100.00);` returns `105.00`.

### Stored procedure
`CALL sp_booking_summary('2026-12-20 09:00:00', '2026-12-20 18:00:00');` returns booking count and booking value grouped by zone and booking status for a requested time window.

### Triggers
`trg_bookings_before_insert` checks vehicle/slot compatibility and rejects overlapping active reservations. `trg_bookings_before_update` applies the overlap check when a booked reservation's slot or time is changed.

### SQL concepts to demonstrate
- JOIN: combine bookings, users, vehicles, slots and zones.
- GROUP BY + aggregates: booking count and revenue by zone/status.
- NOT EXISTS: find slots with no overlapping booking.
- Subquery: compare customer spend against average booking value.
- Constraints: PK, FK, UNIQUE, CHECK and ENUM.

## CO4 — Query optimization

### Indexes
- `idx_booking_slot_time (slot_id, status, start_ts, end_ts)` supports the correlated availability check.
- `idx_booking_user (user_id, start_ts)` supports a user's booking history.
- `idx_slots_zone_active_type_ev (zone_id, is_active, slot_type, is_ev)` supports filtered slot discovery.
- `idx_payment_status_date (payment_status, payment_date)` supports payment reporting.

### Optimized availability query used by Flask
The slot query now evaluates `EXISTS` for each candidate slot rather than loading every overlapping booking into Python. Its correlation begins with `slot_id`, allowing MySQL to use `idx_booking_slot_time`. Amenities are fetched only for the returned slot IDs, rather than scanning all slot amenities.

Run with realistic data to inspect the plan (MySQL 8.0.18+):
```sql
SET @from_ts = '2026-12-20 10:00:00';
SET @to_ts   = '2026-12-20 12:00:00';
EXPLAIN ANALYZE
SELECT s.slot_id, s.slot_number
FROM parking_slots s
WHERE s.is_active = 1
  AND NOT EXISTS (
    SELECT 1 FROM bookings b
    WHERE b.slot_id = s.slot_id
      AND b.status = 'booked'
      AND b.start_ts < @to_ts
      AND b.end_ts > @from_ts
  );
SHOW INDEX FROM bookings;
SHOW INDEX FROM parking_slots;
```

For a fair before/after comparison, capture the original plan before applying the added indexes, then capture the new plan after. Compare access type, chosen key, estimated/actual rows and execution time. Do not claim a numerical speed-up unless measured on the same dataset and machine.

## Transaction processing and concurrency
The application starts a READ COMMITTED transaction, locks the selected slot row with `SELECT ... FOR UPDATE`, checks for overlapping bookings, inserts the booking and pending payment, then commits. Any exception rolls the transaction back. The trigger is a second defensive check.

### Viva demonstration
1. Open two sessions and attempt overlapping reservations for the same slot.
2. Show that one booking succeeds and the other is rejected.
3. Show `SELECT * FROM bookings WHERE slot_id = <id> ORDER BY booking_id DESC;`.
4. Demonstrate rollback in a disposable test transaction: `START TRANSACTION; UPDATE bookings SET status='cancelled' WHERE booking_id=<test_id>; ROLLBACK;` then verify the original status.
5. Run `SELECT fn_parking_total(200.00);` and `CALL sp_booking_summary(@from_ts,@to_ts);`.

## Limitations to state honestly
- MySQL stored routines are not Oracle PL/SQL. Confirm whether your instructor accepts MySQL procedural SQL for the PL/SQL rubric.
- `EXPLAIN ANALYZE` output depends on database size, MySQL version and hardware; collect your own execution evidence.
- A small 16-slot demo dataset may not show meaningful performance gains. Use a separate generated test dataset for performance measurement, not the live demo data.


## Checkout compatibility fix
The Flask booking path calculates the 5% GST total using Python `Decimal` arithmetic
in `database.py`. It no longer calls `fn_parking_total()` at runtime, so checkout
does not fail when a hosting provider or local MySQL database has not imported the
stored function. The stored function remains in `database.sql` and
`dbms_upgrade.sql` for the DBMS stored-function demonstration. Run
`VERIFY_DATABASE_CONNECTION.sql` to confirm which MySQL server/database the app uses.
