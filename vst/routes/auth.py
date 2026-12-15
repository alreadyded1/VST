"""User management and JWT token authentication API routes."""

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request, session
from werkzeug.security import check_password_hash

from vst.auth import (
    _api_user,
    _generate_access_token,
    _generate_refresh_token,
    _revoke_refresh_tokens,
    _too_many_attempts_message,
    api_admin_required,
    api_login_required,
    authenticate,
)
from vst.db import get_db
from vst.extensions import app, hash_password

bp = Blueprint('auth_api', __name__)


@bp.route('/api/users', methods=['GET'])
@api_admin_required
def get_users():
    """Get all users (admin only)"""
    db = get_db()
    users = db.execute('SELECT id, username, is_admin, created_at FROM users ORDER BY created_at DESC').fetchall()
    db.close()
    return jsonify([dict(row) for row in users])


@bp.route('/api/users', methods=['POST'])
@api_admin_required
def create_user():
    """Create new user (admin only)"""
    data = request.json
    username = data.get('username')
    password = data.get('password')
    is_admin = data.get('is_admin', False)

    if not username or not password:
        return jsonify({'error': 'Username and password are required'}), 400

    db = get_db()
    # Check if username already exists
    existing = db.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchone()
    if existing:
        db.close()
        return jsonify({'error': 'Username already exists'}), 400

    password_hash = hash_password(password)
    cursor = db.execute('INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, ?)',
                       (username, password_hash, is_admin))
    user_id = cursor.lastrowid
    db.commit()
    db.close()
    return jsonify({'success': True, 'id': user_id})


@bp.route('/api/users/<int:user_id>', methods=['DELETE'])
@api_admin_required
def delete_user(user_id):
    """Delete a user (admin only)"""
    if user_id == _api_user().id:
        return jsonify({'error': 'Cannot delete your own account'}), 400

    db = get_db()
    _revoke_refresh_tokens(db, user_id)
    db.execute('DELETE FROM users WHERE id = ?', (user_id,))
    db.commit()
    db.close()
    return jsonify({'success': True})


@bp.route('/api/users/<int:user_id>/reset-password', methods=['POST'])
@api_admin_required
def reset_user_password(user_id):
    """Reset user password (admin only)"""
    data = request.json
    new_password = data.get('password')

    if not new_password:
        return jsonify({'error': 'New password is required'}), 400

    db = get_db()
    password_hash = hash_password(new_password)
    db.execute('UPDATE users SET password_hash = ? WHERE id = ?', (password_hash, user_id))
    _revoke_refresh_tokens(db, user_id)
    db.commit()
    if user_id == _api_user().id:
        session.pop('default_password', None)
    db.close()
    return jsonify({'success': True})


@bp.route('/api/change-password', methods=['POST'])
@api_login_required
def change_password():
    """Change own password"""
    data = request.json
    current_password = data.get('current_password')
    new_password = data.get('new_password')

    if not current_password or not new_password:
        return jsonify({'error': 'Current and new password are required'}), 400

    user_id = _api_user().id
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()

    if not user or not check_password_hash(user['password_hash'], current_password):
        db.close()
        return jsonify({'error': 'Current password is incorrect'}), 400

    password_hash = hash_password(new_password)
    db.execute('UPDATE users SET password_hash = ? WHERE id = ?', (password_hash, user_id))
    # Sign out other devices: refresh tokens issued under the old password
    _revoke_refresh_tokens(db, user_id)
    db.commit()
    session.pop('default_password', None)
    db.close()
    return jsonify({'success': True})


@bp.route('/api/auth/login', methods=['POST'])
def api_login():
    """Exchange credentials for access + refresh tokens."""
    data = request.get_json(silent=True) or {}
    username = str(data.get('username') or '').strip()
    password = str(data.get('password') or '')
    if not username or not password:
        return jsonify({'error': 'username and password required'}), 400

    user, retry_after = authenticate(username, password)
    if retry_after:
        response = jsonify({'error': _too_many_attempts_message(retry_after)})
        response.headers['Retry-After'] = str(retry_after)
        return response, 429
    if not user:
        return jsonify({'error': 'Invalid credentials'}), 401

    access_token = _generate_access_token(user['id'], user['username'], user['is_admin'])
    refresh_token = _generate_refresh_token(user['id'])
    return jsonify({
        'access_token': access_token,
        'refresh_token': refresh_token,
        'token_type': 'Bearer',
        'expires_in': int(app.config['JWT_ACCESS_TOKEN_EXPIRES'].total_seconds()),
        'user': {'id': user['id'], 'username': user['username'], 'is_admin': bool(user['is_admin'])},
    })


@bp.route('/api/auth/refresh', methods=['POST'])
def api_refresh():
    """Exchange a refresh token for a new access token."""
    data = request.get_json(silent=True) or {}
    refresh_token = data.get('refresh_token', '')
    if not refresh_token:
        return jsonify({'error': 'refresh_token required'}), 400

    db = get_db()
    row = db.execute(
        'SELECT * FROM refresh_tokens WHERE token = ?', (refresh_token,)
    ).fetchone()

    if not row:
        db.close()
        return jsonify({'error': 'Invalid refresh token'}), 401

    expires_at = datetime.fromisoformat(row['expires_at'])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        db.execute('DELETE FROM refresh_tokens WHERE token = ?', (refresh_token,))
        db.commit()
        db.close()
        return jsonify({'error': 'Refresh token expired'}), 401

    user = db.execute('SELECT * FROM users WHERE id = ?', (row['user_id'],)).fetchone()
    db.close()

    if not user:
        return jsonify({'error': 'User not found'}), 401

    access_token = _generate_access_token(user['id'], user['username'], user['is_admin'])
    return jsonify({
        'access_token': access_token,
        'token_type': 'Bearer',
        'expires_in': int(app.config['JWT_ACCESS_TOKEN_EXPIRES'].total_seconds()),
    })


@bp.route('/api/auth/logout', methods=['POST'])
def api_logout():
    """Revoke a refresh token."""
    data = request.get_json(silent=True) or {}
    refresh_token = data.get('refresh_token', '')
    if refresh_token:
        db = get_db()
        db.execute('DELETE FROM refresh_tokens WHERE token = ?', (refresh_token,))
        db.commit()
        db.close()
    return jsonify({'success': True})
