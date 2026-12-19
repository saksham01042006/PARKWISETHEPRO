-- ParkWise database verification (read-only).
-- Run this in the SAME MySQL connection/server configured in the Flask .env.
SELECT DATABASE() AS current_database,
       @@hostname AS mysql_server,
       @@port AS mysql_port,
       VERSION() AS mysql_version;

SELECT COUNT(*) AS parking_slots FROM parking_slots;
SELECT COUNT(*) AS parking_lots FROM parking_lots;

-- Optional DBMS CO3/CO4 routine status. Checkout no longer depends on this function.
SELECT ROUTINE_SCHEMA, ROUTINE_NAME, ROUTINE_TYPE
FROM information_schema.ROUTINES
WHERE ROUTINE_SCHEMA = DATABASE()
  AND ROUTINE_NAME IN ('fn_parking_total', 'sp_booking_summary');
