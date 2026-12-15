"""Tire sets, install/uninstall log, rotations, and tread depth routes."""

from datetime import datetime

from flask import Blueprint, jsonify, request

from vst.auth import api_login_required
from vst.db import db_session, get_db
from vst.extensions import ApiError, _date, _flag, _number, _payload, _text
from vst.fuel_math import latest_odometer
from vst.money import dollars, to_cents
from vst.routes.services import odometer_warning, refresh_schedule_reminder, tire_rotation_type_id

bp = Blueprint('tires', __name__)


TREAD_REPLACE = 2      # 32nds of an inch: the legal minimum in most places


TREAD_MARGINAL = 4     # worth planning a replacement


def refresh_rotation_reminder(db, vehicle_id):
    type_id = tire_rotation_type_id(db)
    if type_id:
        refresh_schedule_reminder(db, vehicle_id, type_id)


def tread_status(reading):
    """(lowest depth, 'replace' | 'marginal' | 'good') for a tread reading,
    or (None, None) if it has no depths"""
    depths = [d for d in (reading['fl_depth'], reading['fr_depth'], reading['rl_depth'], reading['rr_depth'])
              if d is not None]
    if not depths:
        return None, None
    lowest = min(depths)
    return lowest, 'replace' if lowest <= TREAD_REPLACE else 'marginal' if lowest <= TREAD_MARGINAL else 'good'


def tire_miles(db, tire_id, is_installed, current_odometer):
    """Miles driven on a tire set, from its install / uninstall history. An
    open install counts up to the vehicle's latest odometer. None when the
    history has no odometer readings to go on."""
    events = db.execute('''SELECT event_type, odometer FROM tire_install_log
                           WHERE tire_id = ? ORDER BY date, id''', (tire_id,)).fetchall()
    total = None
    fitted_at = None
    for event in events:
        if event['event_type'] == 'install':
            fitted_at = event['odometer']
        elif fitted_at is not None and event['odometer'] is not None:
            total = (total or 0) + max(event['odometer'] - fitted_at, 0)
            fitted_at = None
        else:
            fitted_at = None
    if is_installed and fitted_at is not None and current_odometer is not None:
        total = (total or 0) + max(current_odometer - fitted_at, 0)
    return total


def _tire_dict(db, row, current_odometer):
    tire = dict(row)
    tire['purchase_price'] = dollars(tire.get('purchase_price_cents'))
    tire['miles_on_set'] = tire_miles(db, tire['id'], tire['is_installed'], current_odometer)
    latest = db.execute('''SELECT * FROM tread_readings WHERE tire_id = ?
                           ORDER BY date DESC, id DESC LIMIT 1''', (tire['id'],)).fetchone()
    lowest, status = tread_status(latest) if latest else (None, None)
    tire['tread'] = {'date': latest['date'], 'lowest': lowest, 'status': status} if latest else None
    return tire


def _tire_fields(data):
    brand = _text(data, 'brand')
    if not brand:
        raise ApiError('Brand is required')
    return {
        'brand': brand,
        'model': _text(data, 'model') or '',
        'size': _text(data, 'size') or '',
        'season': _text(data, 'season') or 'All-Season',
        'dot_code': _text(data, 'dot_code') or '',
        'purchase_date': _date(data, 'purchase_date', 'Purchase date'),
        'purchase_price_cents': to_cents(_number(data, 'purchase_price', 'Purchase price')),
        'installed_date': _date(data, 'installed_date', 'Installed date'),
        'notes': _text(data, 'notes') or '',
    }


def _dated(data, label='Date'):
    """A required date plus an optional odometer, as the tire logs take them"""
    when = _date(data, 'date', label)
    if not when:
        raise ApiError(f'{label} is required')
    return when, _number(data, 'odometer', 'Odometer', integer=True)


@bp.route('/api/tires', methods=['GET'])
@api_login_required
def get_tires():
    vehicle_id = request.args.get('vehicle_id')
    db = get_db()
    if vehicle_id:
        tires = db.execute('SELECT * FROM tires WHERE vehicle_id = ? ORDER BY is_installed DESC, created_at DESC', (vehicle_id,)).fetchall()
    else:
        tires = db.execute('SELECT * FROM tires ORDER BY is_installed DESC, created_at DESC').fetchall()
    odometers = {}
    result = []
    for row in tires:
        if row['vehicle_id'] not in odometers:
            odometers[row['vehicle_id']] = latest_odometer(db, row['vehicle_id'])
        result.append(_tire_dict(db, row, odometers[row['vehicle_id']]))
    db.close()
    return jsonify(result)


@bp.route('/api/tires', methods=['POST'])
@api_login_required
def add_tire():
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('vehicle_id and brand are required')
    f = _tire_fields(data)
    with db_session() as db:
        cursor = db.execute(
            '''INSERT INTO tires (vehicle_id, brand, model, size, season, dot_code,
               purchase_date, purchase_price_cents, is_installed, installed_date, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (vehicle_id, f['brand'], f['model'], f['size'], f['season'], f['dot_code'],
             f['purchase_date'], f['purchase_price_cents'],
             1 if data.get('is_installed') is True or _flag(data, 'is_installed') else 0,
             f['installed_date'], f['notes']))
        tire_id = cursor.lastrowid
    return jsonify({'success': True, 'id': tire_id})


@bp.route('/api/tires/<int:tire_id>', methods=['PUT'])
@api_login_required
def update_tire(tire_id):
    f = _tire_fields(_payload())
    with db_session() as db:
        cursor = db.execute(
            '''UPDATE tires SET brand=?, model=?, size=?, season=?, dot_code=?,
               purchase_date=?, purchase_price_cents=?, installed_date=?, notes=? WHERE id=?''',
            (f['brand'], f['model'], f['size'], f['season'], f['dot_code'],
             f['purchase_date'], f['purchase_price_cents'], f['installed_date'], f['notes'], tire_id))
        if cursor.rowcount == 0:
            raise ApiError('Tire not found', 404)
    return jsonify({'success': True})


def _tire_event(tire_id, event_type):
    when, odometer = _dated(_payload())
    with db_session() as db:
        tire = db.execute('SELECT vehicle_id FROM tires WHERE id = ?', (tire_id,)).fetchone()
        if not tire:
            raise ApiError('Tire not found', 404)
        if event_type == 'install':
            # One set on the vehicle at a time
            db.execute('UPDATE tires SET is_installed = 0 WHERE vehicle_id = ?', (tire['vehicle_id'],))
            db.execute('UPDATE tires SET is_installed = 1, installed_date = ? WHERE id = ?', (when, tire_id))
        else:
            db.execute('UPDATE tires SET is_installed = 0 WHERE id = ?', (tire_id,))
        db.execute('INSERT INTO tire_install_log (tire_id, vehicle_id, event_type, date, odometer) VALUES (?, ?, ?, ?, ?)',
                   (tire_id, tire['vehicle_id'], event_type, when, odometer))
        warning = odometer_warning(db, tire['vehicle_id'], when, odometer)
    return jsonify({'success': True, 'warning': warning})


@bp.route('/api/tires/<int:tire_id>/install', methods=['POST'])
@api_login_required
def install_tire(tire_id):
    """Mark a tire set as currently installed (uninstalls others for the same vehicle)"""
    return _tire_event(tire_id, 'install')


@bp.route('/api/tires/<int:tire_id>/uninstall', methods=['POST'])
@api_login_required
def uninstall_tire(tire_id):
    return _tire_event(tire_id, 'uninstall')


@bp.route('/api/tire-install-log', methods=['GET'])
@api_login_required
def get_tire_install_log():
    vehicle_id = request.args.get('vehicle_id')
    tire_id = request.args.get('tire_id')
    db = get_db()
    query = '''
        SELECT l.*, t.brand || COALESCE(' ' || NULLIF(t.model, ''), '') AS tire_name
        FROM tire_install_log l
        JOIN tires t ON t.id = l.tire_id
    '''
    conditions = []
    params = []
    if vehicle_id:
        conditions.append('l.vehicle_id = ?')
        params.append(vehicle_id)
    if tire_id:
        conditions.append('l.tire_id = ?')
        params.append(tire_id)
    if conditions:
        query += ' WHERE ' + ' AND '.join(conditions)
    query += ' ORDER BY l.date DESC, l.created_at DESC'
    rows = db.execute(query, params).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@bp.route('/api/tires/<int:tire_id>', methods=['DELETE'])
@api_login_required
def delete_tire(tire_id):
    db = get_db()
    db.execute('DELETE FROM tread_readings WHERE tire_id = ?', (tire_id,))
    db.execute('DELETE FROM tire_install_log WHERE tire_id = ?', (tire_id,))
    # Rotations are vehicle history worth keeping; just unlink the tire set
    db.execute('UPDATE tire_rotations SET tire_id = NULL WHERE tire_id = ?', (tire_id,))
    db.execute('DELETE FROM tires WHERE id = ?', (tire_id,))
    db.commit()
    db.close()
    return jsonify({'success': True})


@bp.route('/api/tire-rotations', methods=['GET'])
@api_login_required
def get_tire_rotations():
    """Rotations for a vehicle, newest first: those logged here, plus any
    service record that lists a tire rotation (`from_service`, read-only)."""
    vehicle_id = request.args.get('vehicle_id')
    db = get_db()
    query = '''
        SELECT tr.*, t.brand || COALESCE(' ' || NULLIF(t.model, ''), '') AS tire_name
        FROM tire_rotations tr
        LEFT JOIN tires t ON t.id = tr.tire_id
    '''
    if vehicle_id:
        rows = db.execute(query + ' WHERE tr.vehicle_id = ?', (vehicle_id,)).fetchall()
    else:
        rows = db.execute(query).fetchall()
    rotations = [dict(r, from_service=False, service_id=None) for r in rows]

    type_id = tire_rotation_type_id(db)
    if type_id and vehicle_id:
        for s in db.execute('''SELECT DISTINCT s.id, s.date, s.odometer, s.service_provider
                               FROM service_items si JOIN service_records s ON s.id = si.service_id
                               WHERE si.service_type_id = ? AND s.vehicle_id = ?''',
                            (type_id, vehicle_id)).fetchall():
            rotations.append({'id': None, 'vehicle_id': int(vehicle_id), 'tire_id': None, 'tire_name': None,
                              'date': s['date'], 'odometer': s['odometer'], 'pattern': '',
                              'notes': f"Service record ({s['service_provider']})",
                              'from_service': True, 'service_id': s['id']})
    db.commit()
    db.close()
    rotations.sort(key=lambda r: (r['date'] or '', r['odometer'] or 0), reverse=True)
    return jsonify(rotations)


@bp.route('/api/tire-rotations', methods=['POST'])
@api_login_required
def add_tire_rotation():
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('vehicle_id and date are required')
    when, odometer = _dated(data)
    with db_session() as db:
        cursor = db.execute(
            'INSERT INTO tire_rotations (vehicle_id, date, odometer, pattern, notes, tire_id) VALUES (?, ?, ?, ?, ?, ?)',
            (vehicle_id, when, odometer, _text(data, 'pattern') or '', _text(data, 'notes') or '',
             _number(data, 'tire_id', 'Tire set', integer=True)))
        rotation_id = cursor.lastrowid
        refresh_rotation_reminder(db, vehicle_id)
        warning = odometer_warning(db, vehicle_id, when, odometer)
    return jsonify({'success': True, 'id': rotation_id, 'warning': warning})


@bp.route('/api/tire-rotations/<int:rotation_id>', methods=['DELETE'])
@api_login_required
def delete_tire_rotation(rotation_id):
    with db_session() as db:
        row = db.execute('SELECT vehicle_id FROM tire_rotations WHERE id = ?', (rotation_id,)).fetchone()
        db.execute('DELETE FROM tire_rotations WHERE id = ?', (rotation_id,))
        if row:
            refresh_rotation_reminder(db, row['vehicle_id'])
    return jsonify({'success': True})


@bp.route('/api/tread-readings', methods=['GET'])
@api_login_required
def get_tread_readings():
    vehicle_id = request.args.get('vehicle_id')
    db = get_db()
    if vehicle_id:
        rows = db.execute(
            '''SELECT tr.*, t.brand || COALESCE(' ' || NULLIF(t.model, ''), '') AS tire_name
               FROM tread_readings tr
               LEFT JOIN tires t ON tr.tire_id = t.id
               WHERE tr.vehicle_id = ? ORDER BY tr.date DESC, tr.id DESC''', (vehicle_id,)
        ).fetchall()
    else:
        rows = db.execute('SELECT * FROM tread_readings ORDER BY date DESC, id DESC').fetchall()
    db.close()
    readings = []
    for row in rows:
        reading = dict(row)
        reading['lowest'], reading['status'] = tread_status(row)
        readings.append(reading)
    return jsonify(readings)


@bp.route('/api/tread-readings', methods=['POST'])
@api_login_required
def add_tread_reading():
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('vehicle_id and date are required')
    when, odometer = _dated(data)
    depths = {key: _number(data, key, 'Tread depth') for key in ('fl_depth', 'fr_depth', 'rl_depth', 'rr_depth')}
    with db_session() as db:
        cursor = db.execute(
            '''INSERT INTO tread_readings (vehicle_id, tire_id, date, odometer,
               fl_depth, fr_depth, rl_depth, rr_depth, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (vehicle_id, _number(data, 'tire_id', 'Tire set', integer=True), when, odometer,
             depths['fl_depth'], depths['fr_depth'], depths['rl_depth'], depths['rr_depth'],
             _text(data, 'notes') or ''))
        reading_id = cursor.lastrowid
    lowest, status = tread_status(depths)
    warning = None
    if status == 'replace':
        warning = f'Tread is down to {lowest:g}/32". That is at or below the legal minimum; replace these tires now.'
    elif status == 'marginal':
        warning = f'Tread is down to {lowest:g}/32". Wet grip falls off below 4/32"; plan to replace these tires soon.'
    return jsonify({'success': True, 'id': reading_id, 'lowest': lowest, 'status': status, 'warning': warning})


@bp.route('/api/tread-readings/<int:reading_id>', methods=['DELETE'])
@api_login_required
def delete_tread_reading(reading_id):
    db = get_db()
    db.execute('DELETE FROM tread_readings WHERE id = ?', (reading_id,))
    db.commit()
    db.close()
    return jsonify({'success': True})
