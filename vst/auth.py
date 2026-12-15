"""Authentication, JWT Bearer tokens, upload access guards, and login throttling."""

import posixpath
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps

import jwt
from flask import g, jsonify, request
from flask_login import UserMixin, current_user
from werkzeug.security import check_password_hash

from vst.db import get_db
from vst.extensions import app, login_manager

# Failed-login throttling. Attempts are recorded in the database (not in
# memory) so the limits hold across gunicorn worker processes.
LOGIN_WINDOW = timedelta(minutes=15)
MAX_FAILURES_PER_ACCOUNT = 5    # per client IP + username
MAX_FAILURES_PER_IP = 20        # per client IP, any usernames
DEFAULT_ADMIN_PASSWORD = 'admin'


class User(UserMixin):
    def __init__(self, id, username, is_admin):
        self.id = id
        self.username = username
        self.is_admin = is_admin


@login_manager.user_loader
def load_user(user_id):
    """Load user for Flask-Login"""
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
    db.close()
    if user:
        return User(user['id'], user['username'], user['is_admin'])
    return None


def admin_required(f):
    """Decorator to require admin privileges"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            return jsonify({'error': 'Admin privileges required'}), 403
        return f(*args, **kwargs)
    return decorated_function


# ── JWT helpers ──────────────────────────────────────────────────────────────

def _generate_access_token(user_id, username, is_admin):
    payload = {
        # RFC 7519 requires a string subject; PyJWT >= 2.10 rejects ints
        'sub': str(user_id),
        'username': username,
        'is_admin': bool(is_admin),
        'iat': datetime.now(timezone.utc),
        'exp': datetime.now(timezone.utc) + app.config['JWT_ACCESS_TOKEN_EXPIRES'],
        'type': 'access',
    }
    return jwt.encode(payload, app.config['JWT_SECRET_KEY'], algorithm='HS256')


def _generate_refresh_token(user_id):
    token = secrets.token_urlsafe(48)
    expires_at = datetime.now(timezone.utc) + app.config['JWT_REFRESH_TOKEN_EXPIRES']
    db = get_db()
    db.execute(
        'INSERT INTO refresh_tokens (user_id, token, expires_at) VALUES (?, ?, ?)',
        (user_id, token, expires_at.isoformat())
    )
    db.commit()
    db.close()
    return token


def _get_jwt_user():
    """Return a User from a Bearer token, or None."""
    auth = request.headers.get('Authorization', '')
    if not auth.startswith('Bearer '):
        return None
    token = auth[7:]
    try:
        data = jwt.decode(token, app.config['JWT_SECRET_KEY'], algorithms=['HS256'])
        if data.get('type') != 'access':
            return None
        return User(int(data['sub']), data['username'], data['is_admin'])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        return None


def _api_user():
    """The authenticated user for an API request, whether it came in with a
    JWT or a browser session. current_user alone is anonymous for JWT
    requests."""
    return g.get('jwt_user') or current_user


def _revoke_refresh_tokens(db, user_id):
    db.execute('DELETE FROM refresh_tokens WHERE user_id = ?', (user_id,))


def api_login_required(f):
    """Accepts either a Flask-Login session (web) or a JWT Bearer token (iOS)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        jwt_user = _get_jwt_user()
        if jwt_user is not None:
            g.jwt_user = jwt_user
            return f(*args, **kwargs)
        # Fall back to session-based auth
        if not current_user.is_authenticated:
            return jsonify({'error': 'Authentication required'}), 401
        g.jwt_user = None
        return f(*args, **kwargs)
    return decorated


def api_admin_required(f):
    """Like api_login_required but also requires admin role."""
    @wraps(f)
    def decorated(*args, **kwargs):
        jwt_user = _get_jwt_user()
        if jwt_user is not None:
            if not jwt_user.is_admin:
                return jsonify({'error': 'Admin privileges required'}), 403
            g.jwt_user = jwt_user
            return f(*args, **kwargs)
        if not current_user.is_authenticated:
            return jsonify({'error': 'Authentication required'}), 401
        if not current_user.is_admin:
            return jsonify({'error': 'Admin privileges required'}), 403
        g.jwt_user = None
        return f(*args, **kwargs)
    return decorated


def _is_upload_request():
    """True if this request is for a file under static/uploads/. The path is
    normalized the way the static file handler will resolve it, so variants
    like /static/./uploads/x or /static//uploads/x are caught too."""
    if request.endpoint != 'static':
        return False
    filename = posixpath.normpath((request.view_args or {}).get('filename', '')).lstrip('/')
    return filename == 'uploads' or filename.startswith('uploads/')


@app.before_request
def protect_uploads():
    """Receipts, documents and vehicle photos are private: serve them only
    to a logged-in user (browser session or Bearer token)."""
    if _is_upload_request() and _get_jwt_user() is None and not current_user.is_authenticated:
        return jsonify({'error': 'Authentication required'}), 401


@app.after_request
def no_shared_caching_of_uploads(response):
    if _is_upload_request():
        # Browser may cache for this user; proxies must not share it
        response.headers['Cache-Control'] = 'private, no-cache'
        response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def _login_retry_after(db, ip, username):
    """Seconds until this IP may try this username again, or 0 if allowed"""
    now = datetime.now(timezone.utc)
    db.execute('DELETE FROM login_failures WHERE attempted_at < ?',
               ((now - LOGIN_WINDOW).isoformat(),))
    for where, params, limit in (('ip = ? AND username = ?', (ip, username), MAX_FAILURES_PER_ACCOUNT),
                                 ('ip = ?', (ip,), MAX_FAILURES_PER_IP)):
        rows = db.execute(f'''SELECT attempted_at FROM login_failures WHERE {where}
                              ORDER BY attempted_at DESC LIMIT ?''', params + (limit,)).fetchall()
        if len(rows) >= limit:
            # Sliding window: allowed again once the oldest of the last
            # `limit` failures is older than the window
            oldest = datetime.fromisoformat(rows[-1]['attempted_at'])
            return max(1, int((oldest + LOGIN_WINDOW - now).total_seconds()) + 1)
    return 0


def authenticate(username, password):
    """Check credentials, enforcing the failed-login limits.
    Returns (user_row or None, retry_after_seconds)."""
    ip = request.remote_addr or 'unknown'
    username = username or ''
    db = get_db()
    try:
        retry_after = _login_retry_after(db, ip, username)
        if retry_after:
            db.commit()
            return None, retry_after
        user = db.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
        if user and password and check_password_hash(user['password_hash'], password):
            db.execute('DELETE FROM login_failures WHERE ip = ? AND username = ?', (ip, username))
            db.commit()
            return user, 0
        db.execute('INSERT INTO login_failures (ip, username, attempted_at) VALUES (?, ?, ?)',
                   (ip, username, datetime.now(timezone.utc).isoformat()))
        db.commit()
        return None, 0
    finally:
        db.close()


def _too_many_attempts_message(retry_after):
    minutes = -(-retry_after // 60)  # round up
    return f"Too many failed login attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}."


@lru_cache(maxsize=16)
def _is_default_password_hash(password_hash):
    # Keyed on the hash, so a password change naturally invalidates the cache
    return check_password_hash(password_hash, DEFAULT_ADMIN_PASSWORD)


def default_admin_password_active():
    """True while the built-in admin account still has its default password"""
    db = get_db()
    row = db.execute("SELECT password_hash FROM users WHERE username = 'admin'").fetchone()
    db.close()
    return bool(row) and _is_default_password_hash(row['password_hash'])
