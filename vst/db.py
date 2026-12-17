"""SQLite connection management, settings helpers, schema initialization, and migrations."""

import sqlite3
import sys
from contextlib import contextmanager

from vst.extensions import app, get_database_path, hash_password
from vst.money import migrate_money_to_cents, to_cents

DEFAULT_SERVICE_TYPES = [
    'Oil change', 'Oil filter', 'Tire rotation', 'Wheel alignment', 'Brake pads', 'Brake rotors',
    'Brake fluid', 'Engine air filter', 'Cabin air filter', 'Coolant', 'Transmission fluid',
    'Spark plugs', 'Battery', 'Wiper blades', 'Serpentine belt', 'Inspection', 'Diagnostics',
]

DEFAULT_SPEC_FIELDS = ['License plate', 'Color', 'Tire size', 'Tire pressure', 'Oil type', 'Oil capacity',
                       'Wiper size (driver)', 'Wiper size (passenger)', 'Battery group']

PARTS_CENTS_SQL = '''(SELECT COALESCE(SUM(CAST(ROUND(pi.quantity * pp.unit_cost_cents) AS INTEGER)), 0)
                      FROM part_installs pi
                      JOIN part_purchases pp ON pp.id = pi.purchase_id
                      WHERE pi.service_id = s.id)'''

VEHICLE_ORDER = 'ORDER BY COALESCE(sort_order, 1000000), id'

ACTIVE_VEHICLE = "COALESCE(status, 'active') != 'sold'"

def is_sold(vehicle):
    return (vehicle['status'] or 'active') == 'sold'


def get_db():
    """Create database connection"""
    # Wait for a lock rather than failing at once: under gunicorn several
    # worker processes share the database file
    conn = sqlite3.connect(get_database_path(), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


@contextmanager
def db_session():
    """A connection that commits on success and rolls back on any error"""
    db = get_db()
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def get_setting(key, default='1'):
    """Get a setting value from the database"""
    db = get_db()
    row = db.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    db.close()
    return row['value'] if row else default


def set_setting(key, value):
    """Set a setting value in the database"""
    db = get_db()
    db.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
    db.commit()
    db.close()


def _recalculate_mpg(db, vehicle_id):
    app_mod = sys.modules.get('app')
    if app_mod is not None and hasattr(app_mod, 'recalculate_mpg'):
        return app_mod.recalculate_mpg(db, vehicle_id)
    from vst.fuel_math import recalculate_mpg
    return recalculate_mpg(db, vehicle_id)


def init_db():
    """Initialize database with schema"""
    with app.app_context():
        db = get_db()
        # WAL lets readers proceed while another process writes; the mode is
        # stored in the database file, so this only has to run once
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                is_admin BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS vehicle (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                manufacturer TEXT NOT NULL,
                model TEXT NOT NULL,
                year INTEGER NOT NULL,
                engine TEXT,
                vin TEXT,
                nickname TEXT,
                picture TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS service_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                date DATE NOT NULL,
                cost REAL NOT NULL,
                service_provider TEXT NOT NULL,
                odometer INTEGER,
                comments TEXT,
                repairs_completed TEXT,
                receipt_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            );

            CREATE TABLE IF NOT EXISTS supplies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                part_number TEXT,
                brand TEXT,
                cost REAL NOT NULL,
                quantity INTEGER NOT NULL,
                warranty_start_date DATE,
                warranty_months INTEGER,
                warranty_lifetime BOOLEAN DEFAULT 0,
                receipt_path TEXT,
                remind_to_reorder BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            );

            CREATE TABLE IF NOT EXISTS service_supplies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                service_id INTEGER NOT NULL,
                supply_id INTEGER NOT NULL,
                quantity_used REAL NOT NULL,
                FOREIGN KEY (service_id) REFERENCES service_records (id),
                FOREIGN KEY (supply_id) REFERENCES supplies (id)
            );

            CREATE TABLE IF NOT EXISTS fuel_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                date DATE NOT NULL,
                gallons REAL NOT NULL,
                cost REAL NOT NULL,
                odometer INTEGER NOT NULL,
                location TEXT NOT NULL,
                mpg REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            );

            CREATE TABLE IF NOT EXISTS service_reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                service_type TEXT NOT NULL,
                due_date DATE,
                due_mileage INTEGER,
                notes TEXT,
                completed BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            );

            CREATE TABLE IF NOT EXISTS refresh_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token TEXT UNIQUE NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id)
            );

            CREATE TABLE IF NOT EXISTS login_failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ip TEXT NOT NULL,
                username TEXT NOT NULL,
                attempted_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_login_failures_ip ON login_failures(ip, attempted_at);
        ''')

        # Migration: Add brand column to supplies table if it doesn't exist
        try:
            db.execute('ALTER TABLE supplies ADD COLUMN brand TEXT')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Add odometer column to service_records table if it doesn't exist
        try:
            db.execute('ALTER TABLE service_records ADD COLUMN odometer INTEGER')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Add new columns to supplies table for Parts & Supplies functionality
        migrations = [
            'ALTER TABLE supplies ADD COLUMN part_number TEXT',
            'ALTER TABLE supplies ADD COLUMN manufacturer TEXT',
            'ALTER TABLE supplies ADD COLUMN warranty_start_date DATE',
            'ALTER TABLE supplies ADD COLUMN warranty_months INTEGER',
            'ALTER TABLE supplies ADD COLUMN receipt_path TEXT'
        ]

        for migration in migrations:
            try:
                db.execute(migration)
                db.commit()
            except sqlite3.OperationalError:
                # Column already exists
                pass

        # Migration: Add remind_to_reorder column to supplies table
        try:
            db.execute('ALTER TABLE supplies ADD COLUMN remind_to_reorder BOOLEAN DEFAULT 0')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Add mileage-based warranty tracking columns to supplies table
        mileage_warranty_migrations = [
            'ALTER TABLE supplies ADD COLUMN warranty_start_mileage INTEGER',
            'ALTER TABLE supplies ADD COLUMN warranty_mileage_limit INTEGER'
        ]

        for migration in mileage_warranty_migrations:
            try:
                db.execute(migration)
                db.commit()
            except sqlite3.OperationalError:
                # Column already exists
                pass

        # Migration: Add lifetime warranty flag to supplies table
        try:
            db.execute('ALTER TABLE supplies ADD COLUMN warranty_lifetime BOOLEAN DEFAULT 0')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Add parts tracking columns to supplies table
        parts_tracking_migrations = [
            'ALTER TABLE supplies ADD COLUMN category TEXT',
            'ALTER TABLE supplies ADD COLUMN location TEXT',
            "ALTER TABLE supplies ADD COLUMN condition TEXT DEFAULT 'New'",
            'ALTER TABLE supplies ADD COLUMN supplier TEXT',
            'ALTER TABLE supplies ADD COLUMN purchase_date DATE',
            'ALTER TABLE supplies ADD COLUMN installation_date DATE',
            'ALTER TABLE supplies ADD COLUMN notes TEXT'
        ]

        for migration in parts_tracking_migrations:
            try:
                db.execute(migration)
                db.commit()
            except sqlite3.OperationalError:
                # Column already exists
                pass

        # Migration: Add station column to fuel_records table
        try:
            db.execute('ALTER TABLE fuel_records ADD COLUMN station TEXT')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Copy location data to station field where station is empty
        try:
            db.execute("UPDATE fuel_records SET station = location WHERE station IS NULL OR station = ''")
            db.commit()
        except sqlite3.OperationalError:
            pass

        # Migration: Drop location column from fuel_records table.
        # Only rebuild while the old column still exists: the rebuilt table has
        # no missed_fillup column, so running this on every startup wiped the
        # missed_fillup flag on every fuel record.
        fuel_columns = [row['name'] for row in db.execute('PRAGMA table_info(fuel_records)')]
        if 'location' in fuel_columns:
            try:
                # SQLite doesn't support DROP COLUMN directly, so we need to recreate the table
                db.execute('''CREATE TABLE IF NOT EXISTS fuel_records_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_id INTEGER NOT NULL,
                    date DATE NOT NULL,
                    gallons REAL NOT NULL,
                    cost REAL NOT NULL,
                    odometer INTEGER NOT NULL,
                    station TEXT,
                    mpg REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
                )''')

                # Copy data from old table to new table
                db.execute('''INSERT INTO fuel_records_new (id, vehicle_id, date, gallons, cost, odometer, station, mpg, created_at)
                             SELECT id, vehicle_id, date, gallons, cost, odometer, station, mpg, created_at
                             FROM fuel_records''')

                # Drop old table and rename new table
                db.execute('DROP TABLE fuel_records')
                db.execute('ALTER TABLE fuel_records_new RENAME TO fuel_records')
                db.commit()
            except sqlite3.OperationalError as e:
                # Table already migrated or error
                pass

        # Migration: Add missed_fillup column to fuel_records
        try:
            db.execute('ALTER TABLE fuel_records ADD COLUMN missed_fillup INTEGER DEFAULT 0')
            db.commit()
        except sqlite3.OperationalError:
            # Column already exists
            pass

        # Migration: Add tire_id column to tire_rotations table
        try:
            db.execute('ALTER TABLE tire_rotations ADD COLUMN tire_id INTEGER REFERENCES tires(id)')
            db.commit()
        except sqlite3.OperationalError:
            pass

        # Create tire_install_log table if it doesn't exist
        db.execute('''
            CREATE TABLE IF NOT EXISTS tire_install_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tire_id INTEGER NOT NULL,
                vehicle_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                date TEXT NOT NULL,
                odometer INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (tire_id) REFERENCES tires(id),
                FOREIGN KEY (vehicle_id) REFERENCES vehicle(id)
            )
        ''')
        db.commit()

        # Create default admin user if no users exist
        admin_exists = db.execute('SELECT COUNT(*) as count FROM users').fetchone()
        if admin_exists['count'] == 0:
            # Default admin credentials: username=admin, password=admin
            admin_password_hash = hash_password('admin')
            db.execute('INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, ?)',
                      ('admin', admin_password_hash, 1))
            db.commit()

        # Documents table
        db.execute('''
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                notes TEXT,
                file_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            )
        ''')
        db.commit()

        # Create indexes for performance optimization
        indexes = [
            'CREATE INDEX IF NOT EXISTS idx_service_records_vehicle_id ON service_records(vehicle_id)',
            'CREATE INDEX IF NOT EXISTS idx_service_records_date ON service_records(date DESC)',
            'CREATE INDEX IF NOT EXISTS idx_supplies_vehicle_id ON supplies(vehicle_id)',
            'CREATE INDEX IF NOT EXISTS idx_fuel_records_vehicle_id ON fuel_records(vehicle_id)',
            'CREATE INDEX IF NOT EXISTS idx_fuel_records_date ON fuel_records(date DESC)',
            'CREATE INDEX IF NOT EXISTS idx_fuel_records_odometer ON fuel_records(odometer DESC)',
            'CREATE INDEX IF NOT EXISTS idx_service_reminders_vehicle_id ON service_reminders(vehicle_id)',
            'CREATE INDEX IF NOT EXISTS idx_service_reminders_completed ON service_reminders(completed)',
            'CREATE INDEX IF NOT EXISTS idx_service_reminders_due_date ON service_reminders(due_date)',
            'CREATE INDEX IF NOT EXISTS idx_service_supplies_service_id ON service_supplies(service_id)',
            'CREATE INDEX IF NOT EXISTS idx_service_supplies_supply_id ON service_supplies(supply_id)',
            'CREATE INDEX IF NOT EXISTS idx_documents_vehicle_id ON documents(vehicle_id)'
        ]

        for index_sql in indexes:
            try:
                db.execute(index_sql)
            except sqlite3.OperationalError:
                # Index already exists
                pass

        # Settings table
        db.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        ''')
        db.commit()

        # Tires table
        db.execute('''
            CREATE TABLE IF NOT EXISTS tires (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                brand TEXT NOT NULL,
                model TEXT,
                size TEXT,
                season TEXT DEFAULT 'All-Season',
                dot_code TEXT,
                purchase_date TEXT,
                purchase_price REAL,
                is_installed INTEGER DEFAULT 0,
                installed_date TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle(id)
            )
        ''')
        db.execute('''
            CREATE TABLE IF NOT EXISTS tire_rotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                tire_id INTEGER,
                date TEXT NOT NULL,
                odometer INTEGER,
                pattern TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle(id),
                FOREIGN KEY (tire_id) REFERENCES tires(id)
            )
        ''')
        db.execute('''
            CREATE TABLE IF NOT EXISTS tread_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                tire_id INTEGER,
                date TEXT NOT NULL,
                odometer INTEGER,
                fl_depth REAL,
                fr_depth REAL,
                rl_depth REAL,
                rr_depth REAL,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle(id),
                FOREIGN KEY (tire_id) REFERENCES tires(id)
            )
        ''')
        db.commit()

        # Migration: opt-in per-unit tracking for supplies
        try:
            db.execute('ALTER TABLE supplies ADD COLUMN tracked_individually BOOLEAN DEFAULT 0')
            db.commit()
        except sqlite3.OperationalError:
            pass

        # Individually-tracked physical units of a supply (catalog row = supplies,
        # physical units = supply_units; same pattern as tires/tire_install_log)
        db.execute('''
            CREATE TABLE IF NOT EXISTS supply_units (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supply_id INTEGER NOT NULL,
                vehicle_id INTEGER NOT NULL,
                purchase_date DATE,
                cost REAL,
                status TEXT NOT NULL DEFAULT 'in_stock',
                installation_date DATE,
                installed_service_id INTEGER,
                warranty_start_date DATE,
                warranty_months INTEGER,
                warranty_lifetime BOOLEAN DEFAULT 0,
                warranty_start_mileage INTEGER,
                warranty_mileage_limit INTEGER,
                receipt_path TEXT,
                supplier TEXT,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (supply_id) REFERENCES supplies (id),
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id),
                FOREIGN KEY (installed_service_id) REFERENCES service_records (id)
            )
        ''')
        db.commit()

        # Migration: per-unit supplier. When the column is first added to an
        # existing table, seed it from the parent supply so backfilled units
        # keep their provenance. The ALTER fails once the column exists, so
        # the copy runs exactly once.
        try:
            db.execute('ALTER TABLE supply_units ADD COLUMN supplier TEXT')
            db.execute('''UPDATE supply_units
                          SET supplier = (SELECT s.supplier FROM supplies s
                                          WHERE s.id = supply_units.supply_id)
                          WHERE supplier IS NULL''')
            db.commit()
        except sqlite3.OperationalError:
            pass

        # Migration: link service_supplies rows to a specific unit
        try:
            db.execute('ALTER TABLE service_supplies ADD COLUMN supply_unit_id INTEGER REFERENCES supply_units(id)')
            db.commit()
        except sqlite3.OperationalError:
            pass

        supply_unit_indexes = [
            'CREATE INDEX IF NOT EXISTS idx_supply_units_supply_id ON supply_units(supply_id)',
            'CREATE INDEX IF NOT EXISTS idx_supply_units_vehicle_id ON supply_units(vehicle_id)',
            'CREATE INDEX IF NOT EXISTS idx_supply_units_status ON supply_units(status)'
        ]
        for index_sql in supply_unit_indexes:
            try:
                db.execute(index_sql)
            except sqlite3.OperationalError:
                pass
        db.commit()

        # One-time backfill: supplies that already carry warranty data become
        # individually tracked, with their quantity expanded into unit rows so
        # existing warranty values aren't dropped. Lossy by design: old flat
        # rows can't distinguish units, so each unit gets a copy of the
        # supply-level dates/warranty. Guarded so restarts never re-run it.
        backfilled = db.execute(
            "SELECT value FROM settings WHERE key = 'supply_units_backfilled'").fetchone()
        units_exist = db.execute('SELECT COUNT(*) AS c FROM supply_units').fetchone()['c'] > 0
        if (backfilled is None or backfilled['value'] != '1') and not units_exist:
            warranty_supplies = db.execute('''
                SELECT * FROM supplies
                WHERE warranty_months IS NOT NULL
                   OR warranty_lifetime = 1
                   OR warranty_start_date IS NOT NULL
            ''').fetchall()
            for s in warranty_supplies:
                db.execute('UPDATE supplies SET tracked_individually = 1 WHERE id = ?', (s['id'],))
                unit_count = max(1, int(s['quantity'] or 0))
                status = 'installed' if s['installation_date'] else 'in_stock'
                for _ in range(unit_count):
                    db.execute('''INSERT INTO supply_units
                                  (supply_id, vehicle_id, purchase_date, cost, status,
                                   installation_date, warranty_start_date, warranty_months,
                                   warranty_lifetime, warranty_start_mileage,
                                   warranty_mileage_limit, receipt_path, supplier)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                              (s['id'], s['vehicle_id'], s['purchase_date'], s['cost'],
                               status, s['installation_date'], s['warranty_start_date'],
                               s['warranty_months'], s['warranty_lifetime'] or 0,
                               s['warranty_start_mileage'], s['warranty_mileage_limit'],
                               s['receipt_path'], s['supplier']))
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('supply_units_backfilled', '1')")
            db.commit()

        # Parts, purchases and installs: the model that replaces supplies,
        # supply_units and service_supplies above (see the parts section
        # further down). The old tables are kept, unused, as a backup.
        db.executescript('''
            CREATE TABLE IF NOT EXISTS parts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                part_number TEXT,
                brand TEXT,
                category TEXT,
                location TEXT,
                notes TEXT,
                reorder_threshold REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS part_purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                part_id INTEGER NOT NULL,
                purchase_date DATE,
                supplier TEXT,
                condition TEXT DEFAULT 'New',
                quantity REAL NOT NULL,
                unit_cost REAL NOT NULL DEFAULT 0,
                receipt_path TEXT,
                warranty_months INTEGER,
                warranty_miles INTEGER,
                warranty_lifetime BOOLEAN DEFAULT 0,
                warranty_starts TEXT NOT NULL DEFAULT 'install',
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (part_id) REFERENCES parts (id)
            );

            CREATE TABLE IF NOT EXISTS part_installs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id INTEGER NOT NULL,
                vehicle_id INTEGER,
                service_id INTEGER,
                quantity REAL NOT NULL,
                install_date DATE,
                odometer INTEGER,
                removed_date DATE,
                warranty_start_date DATE,
                warranty_start_mileage INTEGER,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (purchase_id) REFERENCES part_purchases (id),
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id),
                FOREIGN KEY (service_id) REFERENCES service_records (id)
            );

            CREATE INDEX IF NOT EXISTS idx_part_purchases_part_id ON part_purchases(part_id);
            CREATE INDEX IF NOT EXISTS idx_part_installs_purchase_id ON part_installs(purchase_id);
            CREATE INDEX IF NOT EXISTS idx_part_installs_service_id ON part_installs(service_id);
            CREATE INDEX IF NOT EXISTS idx_part_installs_vehicle_id ON part_installs(vehicle_id);
        ''')

        # One-time copy of the old supplies data into the tables above.
        # Guarded by the setting and by the tables being empty, so a restart
        # can never run it twice.
        migrate_money_to_cents(db)
        if not db.execute("SELECT 1 FROM settings WHERE key = 'parts_migrated'").fetchone():
            if not db.execute('SELECT 1 FROM parts LIMIT 1').fetchone():
                migrate_supplies_to_parts(db)
            db.execute("INSERT INTO settings (key, value) VALUES ('parts_migrated', '1')")
            db.commit()

        # Service line items, maintenance schedule and attachments (see the
        # service records section further down)
        db.executescript('''
            CREATE TABLE IF NOT EXISTS service_types (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS service_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                service_id INTEGER NOT NULL,
                service_type_id INTEGER NOT NULL,
                cost REAL,
                notes TEXT,
                FOREIGN KEY (service_id) REFERENCES service_records (id),
                FOREIGN KEY (service_type_id) REFERENCES service_types (id)
            );

            CREATE TABLE IF NOT EXISTS maintenance_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                service_type_id INTEGER NOT NULL,
                interval_miles INTEGER,
                interval_months INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (vehicle_id, service_type_id),
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id),
                FOREIGN KEY (service_type_id) REFERENCES service_types (id)
            );

            CREATE TABLE IF NOT EXISTS service_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                service_id INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                original_name TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (service_id) REFERENCES service_records (id)
            );

            CREATE INDEX IF NOT EXISTS idx_service_items_service_id ON service_items(service_id);
            CREATE INDEX IF NOT EXISTS idx_service_items_type_id ON service_items(service_type_id);
            CREATE INDEX IF NOT EXISTS idx_service_attachments_service_id ON service_attachments(service_id);
        ''')

        for migration in (
                # Done by the owner rather than a shop
                'ALTER TABLE service_records ADD COLUMN diy INTEGER DEFAULT 0',
                # Set on reminders kept up to date from a maintenance schedule;
                # NULL on ones created by hand
                'ALTER TABLE service_reminders ADD COLUMN schedule_id INTEGER'):
            try:
                db.execute(migration)
                db.commit()
            except sqlite3.OperationalError:
                # Column already exists
                pass

        # Starter list of service types, added once. Intervals are left for
        # the owner to set per vehicle, so nothing nags with guessed numbers.
        if not db.execute("SELECT 1 FROM settings WHERE key = 'service_types_seeded'").fetchone():
            for name in DEFAULT_SERVICE_TYPES:
                db.execute('INSERT OR IGNORE INTO service_types (name) VALUES (?)', (name,))
            db.execute("INSERT INTO settings (key, value) VALUES ('service_types_seeded', '1')")
            db.commit()

        # One-time: a service used to hold a single receipt in receipt_path;
        # each becomes the first attachment
        if not db.execute("SELECT 1 FROM settings WHERE key = 'service_attachments_migrated'").fetchone():
            db.execute('''INSERT INTO service_attachments (service_id, file_path)
                          SELECT id, receipt_path FROM service_records
                          WHERE receipt_path IS NOT NULL AND receipt_path != ''
                            AND id NOT IN (SELECT service_id FROM service_attachments)''')
            db.execute("INSERT INTO settings (key, value) VALUES ('service_attachments_migrated', '1')")
            db.commit()

        # Money moves from dollars to whole cents (see the Money section).
        # After every table exists and the older migrations, which still
        # speak dollars, have run.
        migrate_money_to_cents(db)

        for migration in (
                # 0 for a fill-up that didn't fill the tank; its gallons count
                # toward the next full tank's MPG
                'ALTER TABLE fuel_records ADD COLUMN full_tank INTEGER DEFAULT 1',
                'ALTER TABLE fuel_records ADD COLUMN grade TEXT',
                'ALTER TABLE fuel_records ADD COLUMN notes TEXT',
                # Miles and gallons of the full-tank span an MPG covers
                'ALTER TABLE fuel_records ADD COLUMN trip_miles INTEGER',
                'ALTER TABLE fuel_records ADD COLUMN trip_gallons REAL',
                # Driving pace set by the owner, for projecting mileage due dates
                'ALTER TABLE vehicle ADD COLUMN miles_per_year INTEGER',
                # Cost of ownership: odometer when bought, and what it's worth now
                'ALTER TABLE vehicle ADD COLUMN purchase_odometer INTEGER',
                'ALTER TABLE vehicle ADD COLUMN current_value_cents INTEGER',
                # A snoozed reminder stays off the dashboard until this date
                # or odometer reading
                'ALTER TABLE service_reminders ADD COLUMN snoozed_until DATE',
                'ALTER TABLE service_reminders ADD COLUMN snoozed_until_mileage INTEGER',
                # Vehicles page: your order, sold vehicles, stored recall checks
                'ALTER TABLE vehicle ADD COLUMN sort_order INTEGER',
                "ALTER TABLE vehicle ADD COLUMN status TEXT DEFAULT 'active'",
                'ALTER TABLE vehicle ADD COLUMN sold_date DATE',
                'ALTER TABLE vehicle ADD COLUMN sale_price_cents INTEGER',
                'ALTER TABLE vehicle ADD COLUMN recalls_checked_at TEXT',
                'ALTER TABLE vehicle ADD COLUMN recall_campaigns TEXT',
                # The vehicle selected when this user signs in
                'ALTER TABLE users ADD COLUMN default_vehicle_id INTEGER'):
            try:
                db.execute(migration)
                db.commit()
            except sqlite3.OperationalError:
                # Column already exists
                pass

        # One-time: fill in the span columns for existing fuel records
        # (every existing fill-up counts as a full tank, so MPG is unchanged)
        if not db.execute("SELECT 1 FROM settings WHERE key = 'fuel_trips_calculated'").fetchone():
            for v in db.execute('SELECT id FROM vehicle').fetchall():
                _recalculate_mpg(db, v['id'])
            db.execute("INSERT INTO settings (key, value) VALUES ('fuel_trips_calculated', '1')")
            db.commit()

        # Costs of owning a vehicle beyond fuel, service and tires (see the
        # cost of ownership section)
        db.executescript('''
            CREATE TABLE IF NOT EXISTS vehicle_costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                vehicle_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                description TEXT,
                amount_cents INTEGER NOT NULL,
                start_date DATE NOT NULL,
                repeat TEXT NOT NULL DEFAULT 'none',
                end_date DATE,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id)
            );
            CREATE INDEX IF NOT EXISTS idx_vehicle_costs_vehicle_id ON vehicle_costs(vehicle_id);
        ''')

        # Quick specs: fields (an admin can add more) and each vehicle's values
        db.executescript('''
            CREATE TABLE IF NOT EXISTS spec_fields (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                position INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS vehicle_specs (
                vehicle_id INTEGER NOT NULL,
                field_id INTEGER NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (vehicle_id, field_id),
                FOREIGN KEY (vehicle_id) REFERENCES vehicle (id),
                FOREIGN KEY (field_id) REFERENCES spec_fields (id)
            );
        ''')
        if not db.execute("SELECT 1 FROM settings WHERE key = 'spec_fields_seeded'").fetchone():
            for position, name in enumerate(DEFAULT_SPEC_FIELDS):
                db.execute('INSERT OR IGNORE INTO spec_fields (name, position) VALUES (?, ?)', (name, position))
            db.execute("INSERT INTO settings (key, value) VALUES ('spec_fields_seeded', '1')")
            db.commit()

        # Vehicles without a place in the order go after the rest, newest
        # first, which is how the Vehicles page used to list them
        unplaced = db.execute('''SELECT id FROM vehicle WHERE sort_order IS NULL
                                 ORDER BY created_at DESC, id DESC''').fetchall()
        if unplaced:
            start = db.execute('SELECT COALESCE(MAX(sort_order), -1) + 1 AS p FROM vehicle').fetchone()['p']
            for offset, row in enumerate(unplaced):
                db.execute('UPDATE vehicle SET sort_order = ? WHERE id = ?', (start + offset, row['id']))
            db.commit()

        # One-time repair: MPG used to be computed only at insert time, so
        # edits, deletions and backdated fill-ups left stale values behind.
        if not db.execute("SELECT 1 FROM settings WHERE key = 'mpg_recalculated'").fetchone():
            for v in db.execute('SELECT id FROM vehicle').fetchall():
                _recalculate_mpg(db, v['id'])
            db.execute("INSERT INTO settings (key, value) VALUES ('mpg_recalculated', '1')")
            db.commit()

        db.close()


def migrate_supplies_to_parts(db):
    """One-time copy of the old supplies / supply_units / service_supplies
    data into parts, part_purchases and part_installs. The old tables are
    left untouched as a backup. Part ids match the old supply ids.

    Plain supplies become one purchase: what is on hand plus what services
    already used, each use becoming an install. Individually-tracked units
    are grouped into purchases by matching date, cost, supplier, receipt and
    warranty terms; installed or used units become installs."""
    def service(service_id):
        if not service_id:
            return None
        return db.execute('SELECT vehicle_id, date, odometer FROM service_records WHERE id = ?',
                          (service_id,)).fetchone()

    def insert_install(purchase_id, vehicle_id, service_id, quantity, install_date, odometer,
                       start_date, start_mileage, notes=None):
        db.execute('''INSERT INTO part_installs
                      (purchase_id, vehicle_id, service_id, quantity, install_date, odometer,
                       warranty_start_date, warranty_start_mileage, notes)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                   (purchase_id, vehicle_id, service_id, quantity, install_date, odometer,
                    start_date, start_mileage, notes))

    for s in db.execute('SELECT * FROM supplies ORDER BY id').fetchall():
        tracked = bool(s['tracked_individually'])
        db.execute('''INSERT INTO parts (id, name, part_number, brand, category, location, notes,
                                         reorder_threshold, created_at)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                   (s['id'], s['name'], s['part_number'] or None, s['brand'] or None,
                    s['category'] or None, s['location'] or None, s['notes'] or None,
                    1 if s['remind_to_reorder'] else None, s['created_at']))

        # Uses recorded as a plain quantity (not as a specific unit)
        uses = db.execute('''SELECT ss.service_id, ss.quantity_used, sr.vehicle_id, sr.date, sr.odometer
                             FROM service_supplies ss
                             JOIN service_records sr ON sr.id = ss.service_id
                             WHERE ss.supply_id = ? AND ss.supply_unit_id IS NULL''', (s['id'],)).fetchall()
        used = sum(u['quantity_used'] or 0 for u in uses)
        on_hand = 0 if tracked else max(s['quantity'] or 0, 0)
        has_warranty = bool(s['warranty_months'] or s['warranty_lifetime'] or s['warranty_mileage_limit'])

        if not tracked or uses:
            at_purchase = bool(s['warranty_start_date'] and s['warranty_start_date'] == s['purchase_date'])
            start_override = None if at_purchase else s['warranty_start_date']
            # An install date with nothing linking it to a service: the old
            # flat row described a part already on the vehicle. Only treated
            # that way when it carries a warranty; otherwise it stays in
            # stock and the date is kept as a note.
            fitted = bool(not tracked and s['installation_date'] and not uses and on_hand)
            notes = None
            if s['installation_date'] and not (fitted and has_warranty):
                notes = f"Installation date recorded before the parts rebuild: {s['installation_date']}"
            cursor = db.execute('''INSERT INTO part_purchases
                                   (part_id, purchase_date, supplier, condition, quantity, unit_cost_cents,
                                    receipt_path, warranty_months, warranty_miles, warranty_lifetime,
                                    warranty_starts, notes)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                                (s['id'], s['purchase_date'] or None, s['supplier'] or None,
                                 s['condition'] or 'New', on_hand + used, to_cents(s['cost'] or 0),
                                 None if tracked else s['receipt_path'],
                                 s['warranty_months'], s['warranty_mileage_limit'],
                                 1 if s['warranty_lifetime'] else 0,
                                 'purchase' if at_purchase else 'install', notes))
            purchase_id = cursor.lastrowid
            for u in uses:
                insert_install(purchase_id, u['vehicle_id'], u['service_id'], u['quantity_used'],
                               u['date'], u['odometer'], start_override, s['warranty_start_mileage'])
            if fitted and has_warranty:
                insert_install(purchase_id, s['vehicle_id'], None, on_hand, s['installation_date'],
                               None, start_override, s['warranty_start_mileage'])

        if not tracked:
            continue

        groups = {}
        for u in db.execute('SELECT * FROM supply_units WHERE supply_id = ? ORDER BY id', (s['id'],)).fetchall():
            at_purchase = bool(u['warranty_start_date'] and u['warranty_start_date'] == u['purchase_date'])
            key = (u['purchase_date'], u['cost'] if u['cost'] is not None else (s['cost'] or 0),
                   u['supplier'] or None, u['receipt_path'] or s['receipt_path'], u['warranty_months'],
                   u['warranty_mileage_limit'], 1 if u['warranty_lifetime'] else 0, at_purchase)
            groups.setdefault(key, []).append(u)

        for key, units in groups.items():
            purchase_date, unit_cost, supplier, receipt, months, miles, lifetime, at_purchase = key
            kept = [u for u in units if u['status'] != 'returned']
            notes = []
            for u in units:
                if u['notes'] and u['notes'] not in notes:
                    notes.append(u['notes'])
            returned = len(units) - len(kept)
            if returned:
                notes.append(f"{returned} unit{'s' if returned != 1 else ''} returned to the supplier "
                             'before the parts rebuild (not counted in the quantity)')
            for u in kept:
                if u['status'] == 'in_stock' and u['warranty_start_date'] and not at_purchase:
                    notes.append(f"Unit #{u['id']} had a warranty start date of {u['warranty_start_date']} "
                                 'while still in stock')
            cursor = db.execute('''INSERT INTO part_purchases
                                   (part_id, purchase_date, supplier, quantity, unit_cost_cents, receipt_path,
                                    warranty_months, warranty_miles, warranty_lifetime, warranty_starts, notes)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                                (s['id'], purchase_date, supplier, len(kept), to_cents(unit_cost), receipt, months,
                                 miles, lifetime, 'purchase' if at_purchase else 'install',
                                 '\n'.join(notes) or None))
            purchase_id = cursor.lastrowid

            # Units put on the vehicle together become one install
            installs = {}
            for u in kept:
                if u['status'] not in ('installed', 'used'):
                    continue
                linked = service(u['installed_service_id'])
                install_date = u['installation_date'] or (linked['date'] if linked else None)
                odometer = linked['odometer'] if linked else None
                default_start = purchase_date if at_purchase else install_date
                start_date = u['warranty_start_date'] if u['warranty_start_date'] != default_start else None
                start_mileage = u['warranty_start_mileage'] if u['warranty_start_mileage'] != odometer else None
                install_key = (linked['vehicle_id'] if linked else u['vehicle_id'],
                               u['installed_service_id'] if linked else None,
                               install_date, odometer, start_date, start_mileage,
                               'Marked as used before the parts rebuild' if u['status'] == 'used' else None)
                installs[install_key] = installs.get(install_key, 0) + 1
            for install_key, count in installs.items():
                vehicle_id, service_id, install_date, odometer, start_date, start_mileage, note = install_key
                insert_install(purchase_id, vehicle_id, service_id, count, install_date, odometer,
                               start_date, start_mileage, note)
