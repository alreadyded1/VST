"""Service reminder CRUD and snooze routes."""

from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from vst.auth import api_login_required
from vst.db import db_session, get_db
from vst.extensions import ApiError, _date, _flag, _number, _parse_date, _payload, _text
from vst.fuel_math import driving_pace, latest_odometer, projected_date

bp = Blueprint('reminders', __name__)


def reminder_snoozed(reminder, today, odometer):
    """True while a snooze holds: before its date, or below its odometer"""
    until = _parse_date(reminder['snoozed_until'])
    if until and until > today:
        return True
    return (reminder['snoozed_until_mileage'] is not None and odometer is not None
            and odometer < reminder['snoozed_until_mileage'])


@bp.route('/api/reminders', methods=['GET'])
@api_login_required
def get_reminders():
    """Get all service reminders for a vehicle. Open reminders with a due
    mileage also carry `miles_remaining` and, where the vehicle's driving
    pace is known, the `projected_date` it should reach that mileage.
    `snoozed` says whether a snooze is holding it back right now."""
    vehicle_id = request.args.get('vehicle_id')
    db = get_db()

    if vehicle_id:
        reminders = db.execute('SELECT * FROM service_reminders WHERE vehicle_id = ? ORDER BY completed, due_date', (vehicle_id,)).fetchall()
    else:
        reminders = db.execute('SELECT * FROM service_reminders ORDER BY completed, due_date').fetchall()

    today = datetime.now().date()
    vehicles = {}
    result = []
    for row in reminders:
        reminder = dict(row)
        reminder['miles_remaining'] = reminder['projected_date'] = None
        reminder['snoozed'] = False
        if not reminder['completed']:
            if reminder['vehicle_id'] not in vehicles:
                vehicles[reminder['vehicle_id']] = (
                    latest_odometer(db, reminder['vehicle_id']),
                    driving_pace(db, reminder['vehicle_id'])['effective_miles_per_year'])
            odometer, pace = vehicles[reminder['vehicle_id']]
            reminder['snoozed'] = reminder_snoozed(row, today, odometer)
            if reminder['due_mileage'] is not None:
                if odometer is not None:
                    reminder['miles_remaining'] = reminder['due_mileage'] - odometer
                reminder['projected_date'] = projected_date(reminder['due_mileage'], odometer, pace)
        result.append(reminder)
    db.close()
    return jsonify(result)


def _reminder_fields(data, current=None):
    """Validated reminder fields; with `current`, fields not sent keep
    their present value"""
    current = current or {}
    pick = lambda key, read: read() if key in data else current.get(key)
    service_type = pick('service_type', lambda: _text(data, 'service_type'))
    if not service_type:
        raise ApiError('Service type is required')
    due_date = pick('due_date', lambda: _date(data, 'due_date', 'Due date'))
    due_mileage = pick('due_mileage', lambda: _number(data, 'due_mileage', 'Due mileage', integer=True))
    # The form asks for a date or a mileage; the API allows neither, as
    # recall and re-order reminders have no due point
    notes = pick('notes', lambda: _text(data, 'notes') or '')
    return service_type, due_date, due_mileage, notes or ''


def _get_reminder(db, reminder_id):
    reminder = db.execute('SELECT * FROM service_reminders WHERE id = ?', (reminder_id,)).fetchone()
    if not reminder:
        raise ApiError('Reminder not found', 404)
    return reminder


@bp.route('/api/reminders', methods=['POST'])
@api_login_required
def add_reminder():
    """Add new service reminder"""
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('Vehicle ID is required')
    service_type, due_date, due_mileage, notes = _reminder_fields(data)
    with db_session() as db:
        cursor = db.execute('''INSERT INTO service_reminders (vehicle_id, service_type, due_date, due_mileage, notes)
                               VALUES (?, ?, ?, ?, ?)''', (vehicle_id, service_type, due_date, due_mileage, notes))
        reminder_id = cursor.lastrowid
    return jsonify({'success': True, 'id': reminder_id})


@bp.route('/api/reminders/<int:reminder_id>', methods=['PUT'])
@api_login_required
def update_reminder(reminder_id):
    """Edit a reminder and/or mark it complete. `completed` alone works for
    any reminder; the other fields only for reminders made by hand, since a
    scheduled one is kept up to date from the maintenance schedule."""
    data = _payload()
    with db_session() as db:
        reminder = _get_reminder(db, reminder_id)
        if any(key in data for key in ('service_type', 'due_date', 'due_mileage', 'notes')):
            if reminder['schedule_id']:
                raise ApiError('This reminder follows the maintenance schedule. To change when it is due, '
                               'change the interval on the Service Records page.')
            service_type, due_date, due_mileage, notes = _reminder_fields(data, dict(reminder))
            db.execute('''UPDATE service_reminders SET service_type = ?, due_date = ?, due_mileage = ?, notes = ?
                          WHERE id = ?''', (service_type, due_date, due_mileage, notes, reminder_id))
            if (due_date, due_mileage) != (reminder['due_date'], reminder['due_mileage']):
                db.execute('''UPDATE service_reminders SET snoozed_until = NULL, snoozed_until_mileage = NULL
                              WHERE id = ?''', (reminder_id,))
        if 'completed' in data:
            done = data['completed'] in (True, 1, '1', 'true', 'on')
            db.execute('''UPDATE service_reminders SET completed = ?, snoozed_until = NULL,
                          snoozed_until_mileage = NULL WHERE id = ?''', (1 if done else 0, reminder_id))
    return jsonify({'success': True})


@bp.route('/api/reminders/<int:reminder_id>/snooze', methods=['POST'])
@api_login_required
def snooze_reminder(reminder_id):
    """Keep a reminder off the dashboard for `days` days or `miles` miles.
    Its due date and mileage don't change."""
    data = _payload()
    days = _number(data, 'days', 'Days', integer=True)
    miles = _number(data, 'miles', 'Miles', integer=True)
    if not days and not miles:
        raise ApiError('Snooze for a number of days or miles')
    with db_session() as db:
        reminder = _get_reminder(db, reminder_id)
        until = until_mileage = None
        if days:
            until = (datetime.now().date() + timedelta(days=days)).isoformat()
        if miles:
            odometer = latest_odometer(db, reminder['vehicle_id'])
            if odometer is None:
                raise ApiError('There is no odometer reading for this vehicle yet, so snooze by days instead')
            until_mileage = odometer + miles
        db.execute('UPDATE service_reminders SET snoozed_until = ?, snoozed_until_mileage = ? WHERE id = ?',
                   (until, until_mileage, reminder_id))
    return jsonify({'success': True, 'snoozed_until': until, 'snoozed_until_mileage': until_mileage})


@bp.route('/api/reminders/<int:reminder_id>/snooze', methods=['DELETE'])
@api_login_required
def unsnooze_reminder(reminder_id):
    with db_session() as db:
        _get_reminder(db, reminder_id)
        db.execute('UPDATE service_reminders SET snoozed_until = NULL, snoozed_until_mileage = NULL WHERE id = ?',
                   (reminder_id,))
    return jsonify({'success': True})


@bp.route('/api/reminders/<int:reminder_id>', methods=['DELETE'])
@api_login_required
def delete_reminder(reminder_id):
    """Delete a reminder"""
    db = get_db()
    db.execute('DELETE FROM service_reminders WHERE id = ?', (reminder_id,))
    db.commit()
    db.close()
    return jsonify({'success': True})
