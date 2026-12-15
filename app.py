"""Vehicle Maintenance Tracker entry point and compatibility facade.

Production runs gunicorn via wsgi.py (`from app import app, setup`).
Application code lives in the `vst` package; commonly referenced symbols are
re-exported here so existing imports and tests keep working unchanged.
"""

import os

import requests  # noqa: F401 - re-exported for tests mocking app.requests.get
from werkzeug.security import generate_password_hash  # noqa: F401 - monkeypatched by tests/conftest.py

DATABASE = 'instance/vehicle_tracker.db'

from vst.extensions import (  # noqa: E402, F401
    ApiError,
    app,
    get_database_path,
    login_manager,
)
from vst.money import (  # noqa: E402, F401
    MONEY_COLUMNS,
    dollars,
    migrate_money_to_cents,
    to_cents,
)
from vst.db import (  # noqa: E402, F401
    DEFAULT_SERVICE_TYPES,
    DEFAULT_SPEC_FIELDS,
    db_session,
    get_db,
    get_setting,
    init_db,
    migrate_supplies_to_parts,
    set_setting,
)
from vst.auth import (  # noqa: E402, F401
    DEFAULT_ADMIN_PASSWORD,
    LOGIN_WINDOW,
    MAX_FAILURES_PER_ACCOUNT,
    MAX_FAILURES_PER_IP,
    User,
    admin_required,
    api_admin_required,
    api_login_required,
    authenticate,
    default_admin_password_active,
)
from vst.backups import (  # noqa: E402, F401
    backup_dir,
    create_kept_backup,
    list_backups,
    maybe_auto_backup,
    write_backup,
)
from vst.fuel_math import (  # noqa: E402, F401
    recalculate_mpg,
    weighted_avg_mpg,
)
from vst.ownership import (  # noqa: E402, F401
    cost_dates,
    ownership_summary,
)
from vst.routes import register_routes  # noqa: E402

register_routes(app)


def setup():
    """Create runtime directories and bring the database schema up to date.
    Run once per server start, before serving requests (wsgi.py does this for
    gunicorn, in the master process before workers fork)."""
    os.makedirs(os.path.dirname(get_database_path()) or '.', exist_ok=True)
    for sub in ('receipts', 'vehicles', 'documents'):
        os.makedirs(os.path.join(app.config['UPLOAD_FOLDER'], sub), exist_ok=True)
    init_db()


if __name__ == '__main__':
    # Development server; production runs gunicorn via wsgi.py
    setup()
    app.run(host='0.0.0.0', port=5000, debug=False)
