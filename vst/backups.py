"""On-demand full backups and automatic daily SQLite database backups."""

import os
import re
import sqlite3
import threading
import zipfile
from datetime import datetime, timedelta, timezone

from flask import request

from vst.db import get_db, get_setting
from vst.extensions import ApiError, app, get_database_path


BACKUP_NAME = re.compile(r'^(auto-)?vehicle-tracker-\d{8}-\d{6}\.zip$')


BACKUP_INTERVAL = timedelta(hours=24)


BACKUP_CHECK_EVERY = timedelta(minutes=10)


_backup_checked_at = None


BACKUP_README = '''Vehicle Maintenance Tracker backup

To restore, on the server:

  systemctl stop vehicle-tracker
  unzip -o <this file> -d /opt/vehicle-tracker
  chown -R vtracker:vtracker /opt/vehicle-tracker
  systemctl start vehicle-tracker

instance/vehicle_tracker.db  everything you have entered
instance/secret_key, instance/jwt_secret_key
                             the signing keys; restoring them keeps people
                             signed in
static/uploads/              receipts, documents and photos (full backups only)
'''


def backup_dir():
    return os.path.join(os.path.dirname(get_database_path()) or '.', 'backups')


def write_backup(path, include_uploads):
    """Write a backup zip to `path`. The database goes in as a consistent
    snapshot taken with SQLite's own backup, so it is safe while in use."""
    instance = os.path.dirname(get_database_path()) or '.'
    snapshot = path + '.db-snapshot'
    try:
        source = sqlite3.connect(get_database_path(), timeout=15)
        target = sqlite3.connect(snapshot)
        with target:
            source.backup(target)
        target.close()
        source.close()
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('README.txt', BACKUP_README)
            archive.write(snapshot, 'instance/vehicle_tracker.db')
            for key in ('secret_key', 'jwt_secret_key'):
                if os.path.exists(os.path.join(instance, key)):
                    archive.write(os.path.join(instance, key), f'instance/{key}')
            if include_uploads:
                uploads = app.config['UPLOAD_FOLDER']
                for folder, _, files in os.walk(uploads):
                    for name in files:
                        full = os.path.join(folder, name)
                        archive.write(full, 'static/uploads/' + os.path.relpath(full, uploads).replace(os.sep, '/'))
    finally:
        if os.path.exists(snapshot):
            os.remove(snapshot)


def list_backups():
    folder = backup_dir()
    if not os.path.isdir(folder):
        return []
    backups = []
    for name in os.listdir(folder):
        if BACKUP_NAME.match(name):
            stat = os.stat(os.path.join(folder, name))
            backups.append({'name': name, 'size': stat.st_size, 'automatic': name.startswith('auto-'),
                            'created': datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()})
    return sorted(backups, key=lambda b: b['name'].replace('auto-', ''), reverse=True)


def create_kept_backup(automatic=False):
    """Make a database backup in the backups folder, then drop the oldest
    automatic ones beyond the number to keep. Returns its file name."""
    folder = backup_dir()
    os.makedirs(folder, exist_ok=True)
    name = f"{'auto-' if automatic else ''}vehicle-tracker-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    write_backup(os.path.join(folder, name), include_uploads=False)
    keep = max(1, int(get_setting('auto_backup_keep', '7') or 7))
    for old in [b for b in list_backups() if b['automatic']][keep:]:
        os.remove(os.path.join(folder, old['name']))
    return name


def maybe_auto_backup(now=None, background=True):
    """Make the daily automatic backup if one is due. Several worker
    processes may ask at once; whichever manages to move the stored
    timestamp forward does the work. Returns True if this call took it."""
    if get_setting('auto_backup_enabled', '1') != '1':
        return False
    now = now or datetime.now(timezone.utc)
    last = get_setting('auto_backup_last', '')
    try:
        if last and now - datetime.fromisoformat(last) < BACKUP_INTERVAL:
            return False
    except ValueError:
        pass
    db = get_db()
    db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('auto_backup_last', '')")
    claimed = db.execute("UPDATE settings SET value = ? WHERE key = 'auto_backup_last' AND value = ?",
                         (now.isoformat(), last)).rowcount == 1
    db.commit()
    db.close()
    if not claimed:
        return False

    def run():
        try:
            create_kept_backup(automatic=True)
        except Exception as error:   # never let a backup problem break a page
            print(f'Automatic backup failed: {error}')
    if background:
        threading.Thread(target=run, daemon=True).start()
    else:
        run()
    return True


@app.before_request
def auto_backup_check():
    """Cheap, at most every few minutes per worker: is the daily backup due?"""
    global _backup_checked_at
    if app.testing or request.endpoint == 'static':
        return
    now = datetime.now(timezone.utc)
    if _backup_checked_at and now - _backup_checked_at < BACKUP_CHECK_EVERY:
        return
    _backup_checked_at = now
    try:
        maybe_auto_backup(now)
    except Exception as error:
        print(f'Automatic backup check failed: {error}')


def _backup_path(name):
    if not BACKUP_NAME.match(name):
        raise ApiError('Backup not found', 404)
    path = os.path.join(backup_dir(), name)
    if not os.path.isfile(path):
        raise ApiError('Backup not found', 404)
    return path
