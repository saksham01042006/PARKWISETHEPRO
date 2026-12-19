-- ParkWise: one-time, repeatable consolidation to VIT Pune, Bibwewadi.
-- BACK UP the parkwise database before running this script.
-- Run this against the EXISTING parkwise database in MySQL Workbench.
-- It preserves users, vehicles, bookings, payments and existing slot IDs.

USE parkwise;
START TRANSACTION;

-- Keep the existing VIT Parking row. If it is missing, retain the first
-- existing parking-lot row and convert it to the single VIT location.
SET @vit_lot_id := (
    SELECT lot_id FROM parking_lots
    WHERE LOWER(lot_name) = 'vit parking'
    ORDER BY lot_id LIMIT 1
);
SET @vit_lot_id := COALESCE(@vit_lot_id, (SELECT MIN(lot_id) FROM parking_lots));

-- Create the canonical lot only if the database currently has no lot row.
INSERT INTO parking_lots (lot_name, location, opening_time, closing_time)
SELECT 'VIT Parking', 'VIT Pune, Bibwewadi, Pune', '06:00:00', '23:00:00'
WHERE @vit_lot_id IS NULL;
SET @vit_lot_id := COALESCE(@vit_lot_id, LAST_INSERT_ID());

-- Move all existing zones to the canonical VIT Parking lot.
UPDATE zones SET lot_id = @vit_lot_id WHERE lot_id <> @vit_lot_id;

-- Normalize the one remaining lot's details.
UPDATE parking_lots
SET lot_name = 'VIT Parking',
    location = 'VIT Pune, Bibwewadi, Pune',
    opening_time = '06:00:00',
    closing_time = '23:00:00'
WHERE lot_id = @vit_lot_id;

-- Ensure the four expected zones exist and have consistent names.
INSERT INTO zones (lot_id, zone_name)
SELECT @vit_lot_id, 'Zone A (Ground Floor)'
WHERE NOT EXISTS (SELECT 1 FROM zones WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone A%');
INSERT INTO zones (lot_id, zone_name)
SELECT @vit_lot_id, 'Zone B (Bike Deck)'
WHERE NOT EXISTS (SELECT 1 FROM zones WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone B%');
INSERT INTO zones (lot_id, zone_name)
SELECT @vit_lot_id, 'Zone C (EV Charging Bay)'
WHERE NOT EXISTS (SELECT 1 FROM zones WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone C%');
INSERT INTO zones (lot_id, zone_name)
SELECT @vit_lot_id, 'Zone D (Bike Bay)'
WHERE NOT EXISTS (SELECT 1 FROM zones WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone D%');

UPDATE zones SET zone_name='Zone A (Ground Floor)'
WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone A%';
UPDATE zones SET zone_name='Zone B (Bike Deck)'
WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone B%';
UPDATE zones SET zone_name='Zone C (EV Charging Bay)'
WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone C%';
UPDATE zones SET zone_name='Zone D (Bike Bay)'
WHERE lot_id=@vit_lot_id AND zone_name LIKE 'Zone D%';

-- Ensure C1-C4 exist in Zone C and are active EV charging bays.
SET @zone_c_id := (
    SELECT zone_id FROM zones
    WHERE lot_id=@vit_lot_id AND zone_name='Zone C (EV Charging Bay)'
    ORDER BY zone_id LIMIT 1
);
INSERT INTO parking_slots (zone_id, slot_number, slot_type, is_ev, is_active, price_per_hour)
SELECT @zone_c_id, wanted.slot_number, 'car', 1, 1, 55.00
FROM (
    SELECT 'C1' AS slot_number UNION ALL
    SELECT 'C2' UNION ALL SELECT 'C3' UNION ALL SELECT 'C4'
) AS wanted
WHERE NOT EXISTS (
    SELECT 1 FROM parking_slots existing
    WHERE existing.zone_id=@zone_c_id
      AND UPPER(existing.slot_number)=wanted.slot_number
);

UPDATE parking_slots
SET slot_type='car', is_ev=1, is_active=1, price_per_hour=55.00
WHERE zone_id=@zone_c_id AND UPPER(slot_number) IN ('C1','C2','C3','C4');

-- Ensure exactly four active bays in Zones A, B and D.
-- Existing slot rows/IDs are retained for historical booking references; extras are deactivated.
SET @zone_a_id := (SELECT zone_id FROM zones WHERE lot_id=@vit_lot_id AND zone_name='Zone A (Ground Floor)' ORDER BY zone_id LIMIT 1);
SET @zone_b_id := (SELECT zone_id FROM zones WHERE lot_id=@vit_lot_id AND zone_name='Zone B (Bike Deck)' ORDER BY zone_id LIMIT 1);
SET @zone_d_id := (SELECT zone_id FROM zones WHERE lot_id=@vit_lot_id AND zone_name='Zone D (Bike Bay)' ORDER BY zone_id LIMIT 1);

-- Ensure A1-A4, B1-B4 and D1-D4 exist (idempotent).
INSERT INTO parking_slots (zone_id, slot_number, slot_type, is_ev, is_active, price_per_hour)
SELECT @zone_a_id, wanted.slot_number, 'car', 0, 1,
       CASE WHEN wanted.slot_number='A4' THEN 35.00 ELSE 30.00 END
FROM (SELECT 'A1' AS slot_number UNION ALL SELECT 'A2' UNION ALL SELECT 'A3' UNION ALL SELECT 'A4') wanted
WHERE NOT EXISTS (SELECT 1 FROM parking_slots s WHERE s.zone_id=@zone_a_id AND UPPER(s.slot_number)=wanted.slot_number);

INSERT INTO parking_slots (zone_id, slot_number, slot_type, is_ev, is_active, price_per_hour)
SELECT @zone_b_id, wanted.slot_number, 'bike', 0, 1, 15.00
FROM (SELECT 'B1' AS slot_number UNION ALL SELECT 'B2' UNION ALL SELECT 'B3' UNION ALL SELECT 'B4') wanted
WHERE NOT EXISTS (SELECT 1 FROM parking_slots s WHERE s.zone_id=@zone_b_id AND UPPER(s.slot_number)=wanted.slot_number);

INSERT INTO parking_slots (zone_id, slot_number, slot_type, is_ev, is_active, price_per_hour)
SELECT @zone_d_id, wanted.slot_number, 'bike', 0, 1, 15.00
FROM (SELECT 'D1' AS slot_number UNION ALL SELECT 'D2' UNION ALL SELECT 'D3' UNION ALL SELECT 'D4') wanted
WHERE NOT EXISTS (SELECT 1 FROM parking_slots s WHERE s.zone_id=@zone_d_id AND UPPER(s.slot_number)=wanted.slot_number);

-- No slots numbered above 4 are active in any zone.
-- Deactivate any previously-created extra rows so they disappear from the live map
-- and Find Slot, while preserving rows referenced by historical bookings.
UPDATE parking_slots SET is_active=0
WHERE zone_id=@zone_a_id AND UPPER(slot_number) REGEXP '^A[0-9]+$' AND CAST(SUBSTRING(UPPER(slot_number),2) AS UNSIGNED)>4;
UPDATE parking_slots SET is_active=0
WHERE zone_id=@zone_b_id AND UPPER(slot_number) REGEXP '^B[0-9]+$' AND CAST(SUBSTRING(UPPER(slot_number),2) AS UNSIGNED)>4;
UPDATE parking_slots SET is_active=0
WHERE zone_id=@zone_c_id AND UPPER(slot_number) REGEXP '^C[0-9]+$' AND CAST(SUBSTRING(UPPER(slot_number),2) AS UNSIGNED)>4;
UPDATE parking_slots SET is_active=0
WHERE zone_id=@zone_d_id AND UPPER(slot_number) REGEXP '^D[0-9]+$' AND CAST(SUBSTRING(UPPER(slot_number),2) AS UNSIGNED)>4;

-- Normalize A and B slot types while retaining their current prices/bookings.
UPDATE parking_slots s
JOIN zones z ON z.zone_id=s.zone_id
SET s.slot_type='car', s.is_ev=0, s.is_active=1
WHERE z.lot_id=@vit_lot_id AND UPPER(s.slot_number) IN ('A1','A2','A3','A4');

UPDATE parking_slots s
JOIN zones z ON z.zone_id=s.zone_id
SET s.slot_type='bike', s.is_ev=0, s.is_active=1
WHERE z.lot_id=@vit_lot_id AND UPPER(s.slot_number) IN ('B1','B2','B3','B4');

UPDATE parking_slots s
JOIN zones z ON z.zone_id=s.zone_id
SET s.slot_type='bike', s.is_ev=0, s.is_active=1
WHERE z.lot_id=@vit_lot_id AND UPPER(s.slot_number) IN ('D1','D2','D3','D4');

-- Remove the other parking-lot records only after all their zones have moved.
DELETE FROM parking_lots WHERE lot_id <> @vit_lot_id;

COMMIT;

-- Verification: should return exactly 1 lot, 4 zones and 16 active slots.
SELECT COUNT(*) AS parking_lot_count FROM parking_lots;
SELECT z.zone_name, SUM(CASE WHEN s.is_active=1 THEN 1 ELSE 0 END) AS active_slot_count
FROM zones z
LEFT JOIN parking_slots s ON s.zone_id=z.zone_id
GROUP BY z.zone_id, z.zone_name
ORDER BY z.zone_id;
SELECT s.slot_number, s.is_ev, s.is_active, z.zone_name, l.lot_name
FROM parking_slots s
JOIN zones z ON z.zone_id=s.zone_id
JOIN parking_lots l ON l.lot_id=z.lot_id
ORDER BY z.zone_id, s.slot_number;
