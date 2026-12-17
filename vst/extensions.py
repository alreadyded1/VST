"""Shared Flask app instance, configuration, request parsing, and upload helpers."""

import calendar
import os
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta

from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_login import LoginManager
from werkzeug.security import generate_password_hash as _default_generate_password_hash
from werkzeug.utils import secure_filename

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATABASE_DEFAULT = 'instance/vehicle_tracker.db'


def get_database_path():
    """Return the active SQLite database path, honoring test monkeypatches on app.DATABASE."""
    app_mod = sys.modules.get('app')
    if app_mod is not None and hasattr(app_mod, 'DATABASE'):
        return app_mod.DATABASE
    return DATABASE_DEFAULT


def hash_password(password):
    """Hash a password, honoring test monkeypatches on app.generate_password_hash."""
    app_mod = sys.modules.get('app')
    fn = getattr(app_mod, 'generate_password_hash', None) if app_mod is not None else None
    if fn is not None:
        return fn(password)
    return _default_generate_password_hash(password)


def _load_or_create_secret(name):
    """Return a random secret persisted under instance/, creating it on first
    use. A hardcoded fallback would let anyone forge session cookies; a
    per-process random one would log everyone out (and void every JWT) on
    each restart."""
    path = os.path.join(os.path.dirname(get_database_path()) or '.', name)
    try:
        with open(path) as f:
            value = f.read().strip()
            if value:
                return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(value)
    return value


# Pin root_path to the repo root so templates/ and static/ resolve identically
# to when Flask(__name__) lived in top-level app.py.
app = Flask('app', root_path=ROOT_DIR)

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY') or _load_or_create_secret('secret_key')
app.config['JWT_SECRET_KEY'] = os.environ.get('JWT_SECRET_KEY') or _load_or_create_secret('jwt_secret_key')
# Lax keeps the session cookie off cross-site POST/PUT/DELETE requests, which
# is the app's CSRF protection for the browser UI.
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(hours=1)
app.config['JWT_REFRESH_TOKEN_EXPIRES'] = timedelta(days=30)
app.config['UPLOAD_FOLDER'] = os.path.join(app.static_folder, 'uploads')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size
app.config['ALLOWED_EXTENSIONS'] = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'webp'}

# API clients (iOS) authenticate with Bearer tokens, so cross-origin requests
# never need cookies. Allowing credentials with a wildcard origin would let
# any website read the API with a logged-in user's session.
CORS(app, resources={r'/api/*': {'origins': '*'}}, supports_credentials=False)


@app.context_processor
def inject_static_version():
    """Version static asset URLs by file mtime so browsers cache them
    until the file actually changes."""
    def static_v(filename):
        try:
            return int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            return 0
    return {'static_v': static_v}


# Flask-Login setup
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access this page.'


class ApiError(Exception):
    """Raised anywhere inside a request to answer with a JSON error"""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


@app.errorhandler(ApiError)
def handle_api_error(error):
    return jsonify({'error': error.message}), error.status


@app.errorhandler(sqlite3.IntegrityError)
def handle_integrity_error(error):
    if 'FOREIGN KEY constraint failed' in str(error):
        return jsonify({'error': 'Referenced record does not exist or is still in use'}), 400
    raise error


def _payload():
    """Request fields from either a form post (needed for uploads) or JSON"""
    if request.form or request.files:
        return request.form
    return request.get_json(silent=True) or {}


def _text(data, key):
    value = data.get(key)
    if value is None or str(value).strip() == '':
        return None
    return str(value).strip()


def _number(data, key, label, integer=False, minimum=0):
    """An optional number from the request, or None when blank"""
    raw = _text(data, key)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ApiError(f'{label} must be a number')
    if value != value or value in (float('inf'), float('-inf')):
        raise ApiError(f'{label} must be a number')
    if minimum is not None and value < minimum:
        raise ApiError(f'{label} cannot be less than {minimum:g}')
    return int(value) if integer else value


def _flag(data, key):
    return str(data.get(key, '')).lower() in ('on', '1', 'true', 'yes')


def _parse_date(text):
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _date(data, key, label):
    """An optional YYYY-MM-DD date from the request, or None when blank"""
    raw = _text(data, key)
    if raw is None:
        return None
    if _parse_date(raw) is None:
        raise ApiError(f'{label} must be a date (YYYY-MM-DD)')
    return raw


def allowed_file(filename):
    """Check if file extension is allowed"""
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']


def save_upload(field, subdir):
    """Save the uploaded file in request.files[field] under uploads/<subdir>
    and return its static-relative path, or None if nothing valid was sent.
    The random suffix keeps two uploads of the same name in the same second
    from overwriting each other."""
    return _store_upload(request.files.get(field), subdir)


def _store_upload(file, subdir):
    if not (file and file.filename and allowed_file(file.filename)):
        return None
    filename = (f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}_"
                f"{secure_filename(file.filename)}")
    folder = os.path.join(app.config['UPLOAD_FOLDER'], subdir)
    os.makedirs(folder, exist_ok=True)
    file.save(os.path.join(folder, filename))
    return f'uploads/{subdir}/{filename}'


def save_uploads(field, subdir):
    """Save every valid file sent under request.files[field]. Returns a list
    of (static-relative path, original file name)."""
    saved = []
    for file in request.files.getlist(field):
        path = _store_upload(file, subdir)
        if path:
            saved.append((path, file.filename))
    return saved


def remove_upload(static_path):
    """Delete an uploaded file given its static-relative path (e.g.
    'uploads/receipts/x.pdf'). Missing files are ignored."""
    if not static_path:
        return
    full_path = os.path.join(app.static_folder, static_path)
    try:
        os.remove(full_path)
    except OSError:
        pass


def add_months(start, months):
    """`start` moved forward by whole months, clamped to the month's last day"""
    year = start.year + (start.month - 1 + months) // 12
    month = (start.month - 1 + months) % 12 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)
