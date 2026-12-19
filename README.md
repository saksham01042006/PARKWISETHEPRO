# ParkWise — Smart Parking Management System

A DBMS course project demonstrating a relational database and a Flask web application. The frontend provides an interactive parking map, time-based slot search, booking, booking history, cancellation, extension and a simulated checkout. MySQL is the source of truth for slot availability and booking records; if MySQL is unavailable, the UI shows an error instead of silently displaying fake slot data.

## Project structure

```text
parkwise/
├── app.py                 # Flask routes and request validation
├── database.py            # MySQL connection pool, queries and transactions
├── database.sql           # Schema, seed data, views, triggers and report queries
├── templates/index.html   # Main UI
├── static/style.css       # UI styles
├── static/script.js       # Frontend API integration
├── .env.example           # Environment variable template (safe to commit)
├── PROJECT_REPORT.md      # Report content for submission
├── ER_DIAGRAM.mmd         # Mermaid ER diagram source
├── VIVA_QUESTIONS.md      # Viva preparation and demo flow
├── tests.py               # API route tests (mocked data layer)
└── requirements.txt       # Python dependencies
```

## Requirements
- Python 3.10 or newer
- MySQL 8.0 or newer (InnoDB)
- A terminal with the MySQL client, or MySQL Workbench to execute the SQL script

## Local setup (Windows PowerShell)

1. Open a terminal in the project directory.
2. Create and activate a virtual environment:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

3. Install packages:

   ```powershell
   python -m pip install -r requirements.txt
   ```

4. Create the local environment file and enter your actual MySQL root password:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   Set `DB_PASSWORD` to the password you use for `mysql -u root -p`. Do not share or commit `.env`.
5. Import the schema only if you need a fresh database:

   ```powershell
   mysql -u root -p < database.sql
   ```

   **Warning:** `database.sql` drops and recreates the `parkwise` database. Back up any existing project data before running it.

   If PowerShell does not accept input redirection for your MySQL setup, open MySQL Workbench and run the full `database.sql` script there. The script uses MySQL `DELIMITER` for triggers.

6. Start Flask:

   ```powershell
   python app.py
   ```

7. Open `http://127.0.0.1:5000/api/health`. It checks both the MySQL connection and the required schema columns. Then open `http://127.0.0.1:5000`.

**Important:** this version of `database.py` is written for the schema in the included `database.sql` file (`start_ts`/`end_ts`, slots linked through `zones`, and prices stored on `parking_slots`). Do not run `migrate.sql` or `migrate.py` on this fresh schema; those are for an older database layout. The included `database.sql` drops and recreates `parkwise`, so back up data before importing it again.

## Test routes without the browser

- Health: `GET http://127.0.0.1:5000/api/health`
- Slots: `GET /api/slots?location=VIT%20Parking&vehicle_type=car&booking_date=2026-10-20&start_time=10:00&duration_hours=2`
- EV charging bays: `GET /api/slots?vehicle_type=ev`
- Booking history: `GET /api/bookings?user_id=1&status=all`
- Dashboard: `GET /api/stats`

Booking, cancellation and extension endpoints accept JSON. Examples and response expectations are described in `PROJECT_REPORT.md` and the JavaScript frontend.

## Automated route tests

After installing the requirements, run:

```powershell
python -m unittest tests.py
```

These tests mock database functions and do not replace end-to-end testing against a real MySQL server. Use the test plan in `PROJECT_REPORT.md` for database integration checks.

## Demo data

The SQL seed creates sample users, vehicles, lots, zones, 12 spaces (A1–A4 standard cars, B1–B4 bikes and C1–C4 EV charging bays), amenities and booking/payment history. Slot numbers are unique across both lots. No sign-in is required: the frontend and API use demo user ID `1` for bookings. This is a local classroom demonstration configuration, not production authentication; bookings are not private to individual visitors.

Payment methods are simulated; the application does not process real UPI, card or cash transactions. The demo UPI ID is illustrative only. The hero parking strip is a visual interaction demo; the main map, slot cards and booking history are driven by the Flask/MySQL API.

## Database features to explain in viva

- Primary and foreign keys, `UNIQUE`, `NOT NULL`, `CHECK` constraints and `ENUM` statuses
- One-to-many relationships and the `slot_amenities` many-to-many bridge table
- Availability query using `NOT EXISTS` and time-range overlap conditions
- Transaction boundaries, `SELECT ... FOR UPDATE`, commit and rollback
- Indexes for booking lookups, views for reporting and triggers for validation
- Stored price snapshots and extension audit history

## Docker / deployment note

The included Dockerfile runs Flask through Gunicorn. A deployed instance also needs a reachable MySQL service and environment variables (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`). Do not deploy this version publicly without adding real authentication, authorization and a real payment-provider integration.

## Personal accounts and administrator access

- Open `/register` to create a personal account. Registration also saves the user's first vehicle.
- Sign in at `/login`; booking, booking history and profile data are scoped to the signed-in user session.
- The seeded administrator account is `admin@parkwise.com` with password `admin123` (change this password before using the project beyond a local demonstration).
- Administrators see an **Admin** navigation item with registered-user and booking totals. The endpoint is protected by the `admin` role in the database.
- Night mode is available from the top bar and is saved in the browser.
- Main sections now navigate as separate views: Home, Live Lot Map, Find Slot, My Bookings, My History and (for admins) Admin.
- Set a private `FLASK_SECRET_KEY` in `.env` before using accounts. Do not publish `.env` or real user data.

### SQL Monitor

Administrators can open **SQL Monitor** from the database overview at `/admin`. The monitor observes SQL statements executed through the application's `database.py` cursor contexts, and provides operation counts, success/failure status, timing, timestamps, filtering, search, automatic refresh and clear-log controls. Both the page and its APIs require an administrator session.

Logs are kept in process memory (up to 500 feed entries) and are cleared when the Flask process restarts. Bound parameter values and inline SQL literals are redacted; no additional database table or schema migration is required.


## Single-location setup (VIT Pune, Bibwewadi)

The booking portal now has one fixed parking location: **VIT Parking – VIT Pune, Bibwewadi**.
The A and B zones and all EV charging bays (C1, C2, C3 and C4) are part of this location.

- For a fresh setup, import `database.sql` as usual; it seeds only the VIT parking lot.
- For an existing database, take a backup and run `consolidate_location.sql` against the `parkwise` database. This moves the existing zones under VIT Parking and preserves slot IDs and booking history.
