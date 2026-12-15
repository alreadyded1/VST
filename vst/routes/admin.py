"""Admin backup download and configuration routes."""

import os
import tempfile
from datetime import datetime

from flask import Blueprint, jsonify, send_file

from vst.auth import api_admin_required
from vst.backups import (
    _backup_path,
    backup_dir,
    create_kept_backup,
    list_backups,
    write_backup,
)
from vst.db import get_setting, set_setting
from vst.extensions import ApiError, _number, _payload

bp = Blueprint('admin_api', __name__)


@bp.route('/api/admin/backups', methods=['GET'])
@api_admin_required
def get_backups():
    return jsonify({
        'backups': list_backups(),
        'enabled': get_setting('auto_backup_enabled', '1') == '1',
        'keep': int(get_setting('auto_backup_keep', '7') or 7),
        'last_automatic': get_setting('auto_backup_last', '') or None,
        'folder': os.path.abspath(backup_dir()),
    })


@bp.route('/api/admin/backups', methods=['POST'])
@api_admin_required
def create_backup():
    """Make a database backup now and keep it on the server"""
    return jsonify({'success': True, 'name': create_kept_backup()})


@bp.route('/api/admin/backups/settings', methods=['POST'])
@api_admin_required
def update_backup_settings():
    data = _payload()
    if 'enabled' in data:
        set_setting('auto_backup_enabled', '1' if data['enabled'] in (True, 1, '1', 'true', 'on') else '0')
    if 'keep' in data:
        keep = _number(data, 'keep', 'Backups to keep', integer=True, minimum=1)
        if keep is None or keep > 365:
            raise ApiError('Backups to keep must be between 1 and 365')
        set_setting('auto_backup_keep', str(keep))
    return jsonify({'success': True})


@bp.route('/api/admin/backups/<name>', methods=['GET'])
@api_admin_required
def download_backup(name):
    return send_file(os.path.abspath(_backup_path(name)), as_attachment=True, download_name=name)


@bp.route('/api/admin/backups/<name>', methods=['DELETE'])
@api_admin_required
def delete_backup(name):
    os.remove(_backup_path(name))
    return jsonify({'success': True})


@bp.route('/api/admin/backup/download', methods=['GET'])
@api_admin_required
def download_full_backup():
    """Build a full backup (database, keys and every uploaded file) and send
    it to the browser. Nothing is left on the server."""
    handle, path = tempfile.mkstemp(suffix='.zip')
    os.close(handle)
    try:
        write_backup(path, include_uploads=True)
    except Exception:
        os.remove(path)
        raise
    name = f"vehicle-tracker-full-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    response = send_file(path, as_attachment=True, download_name=name, mimetype='application/zip')
    response.call_on_close(lambda: os.path.exists(path) and os.remove(path))
    return response
