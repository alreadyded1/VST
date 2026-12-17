"""Service records, service types, maintenance schedule, and service CSV routes."""

import csv
import io
import json
from datetime import datetime

from flask import Blueprint, jsonify, make_response, request

from vst.auth import api_login_required
from vst.db import PARTS_CENTS_SQL, db_session, get_db
from vst.extensions import (
    ApiError,
    _date,
    _flag,
    _number,
    _parse_date,
    _payload,
    _text,
    add_months,
    remove_upload,
    save_upload,
    save_uploads,
)
from vst.fuel_math import driving_pace, latest_odometer, projected_date
from vst.money import dollars, to_cents
from vst.routes.parts import allocate_install, load_installs, purchase_with_remaining

bp = Blueprint('services', __name__)


SERVICE_SELECT = f'''
    SELECT s.*, s.cost_cents / 100.0 AS cost, {PARTS_CENTS_SQL} / 100.0 AS supplies_cost,
           (SELECT GROUP_CONCAT(st.name, ', ') FROM service_items si
            JOIN service_types st ON st.id = si.service_type_id
            WHERE si.service_id = s.id) AS service_types,
           (SELECT GROUP_CONCAT(si.service_type_id) FROM service_items si
            WHERE si.service_id = s.id) AS service_type_ids,
           (SELECT COUNT(*) FROM service_attachments a WHERE a.service_id = s.id) AS attachment_count
    FROM service_records s'''


SERVICE_TEXT_MATCH = '''(LOWER(s.service_provider) LIKE :q OR LOWER(s.comments) LIKE :q
                         OR LOWER(s.repairs_completed) LIKE :q
                         OR s.id IN (SELECT si.service_id FROM service_items si
                                     JOIN service_types st ON st.id = si.service_type_id
                                     WHERE LOWER(st.name) LIKE :q))'''


MAINTENANCE_DUE_SOON_DAYS = 30


MAINTENANCE_DUE_SOON_MILES = 500


TIRE_ROTATION_TYPE = 'Tire rotation'


def tire_rotation_type_id(db):
    """The service type that tire rotations count toward, or None. Found by
    name once and then remembered by id, so renaming the type keeps the
    link; deleting the type ends it."""
    row = db.execute("SELECT value FROM settings WHERE key = 'tire_rotation_type_id'").fetchone()
    if row:
        exists = db.execute('SELECT id FROM service_types WHERE id = ?', (row['value'],)).fetchone()
        return exists['id'] if exists else None
    found = db.execute('SELECT id FROM service_types WHERE name = ? COLLATE NOCASE',
                       (TIRE_ROTATION_TYPE,)).fetchone()
    if not found:
        return None
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('tire_rotation_type_id', ?)",
               (str(found['id']),))
    return found['id']


def _service_dict(row):
    service = dict(row)
    ids = service.get('service_type_ids')
    service['service_type_ids'] = [int(i) for i in ids.split(',')] if ids else []
    service['diy'] = bool(service.get('diy'))
    return service


@bp.route('/api/services', methods=['GET'])
@api_login_required
def get_services():
    """Get all service records for a vehicle with optional pagination"""
    vehicle_id = request.args.get('vehicle_id')
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', 20, type=int)

    db = get_db()
    if vehicle_id:
        where_clause = ' WHERE s.vehicle_id = ?'
        params = (vehicle_id,)
    else:
        where_clause = ''
        params = ()
    query = SERVICE_SELECT + where_clause + ' ORDER BY s.date DESC, s.id DESC'

    if page is not None:
        total_count = db.execute('SELECT COUNT(*) AS total FROM service_records s' + where_clause,
                                 params).fetchone()['total']
        offset = (page - 1) * per_page
        services = db.execute(query + ' LIMIT ? OFFSET ?', params + (per_page, offset)).fetchall()
        db.close()
        return jsonify({
            'data': [_service_dict(row) for row in services],
            'total': total_count,
            'page': page,
            'per_page': per_page,
            'total_pages': (total_count + per_page - 1) // per_page
        })

    # Return all results (backwards compatibility)
    services = db.execute(query, params).fetchall()
    db.close()
    return jsonify([_service_dict(row) for row in services])


@bp.route('/api/services/<int:service_id>', methods=['GET'])
@api_login_required
def get_service(service_id):
    """Get a specific service record with its line items, parts and attachments"""
    db = get_db()
    service = db.execute(SERVICE_SELECT + ' WHERE s.id = ?', (service_id,)).fetchone()
    if not service:
        db.close()
        return jsonify(None), 404

    installs = load_installs(db, 'pi.service_id = ?', (service_id,))
    items = db.execute('''SELECT si.id, si.service_type_id AS type_id, st.name,
                                 si.cost_cents / 100.0 AS cost, si.notes
                          FROM service_items si
                          JOIN service_types st ON st.id = si.service_type_id
                          WHERE si.service_id = ? ORDER BY si.id''', (service_id,)).fetchall()
    attachments = db.execute('''SELECT id, file_path, original_name FROM service_attachments
                                WHERE service_id = ? ORDER BY id''', (service_id,)).fetchall()
    db.close()

    result = _service_dict(service)
    result['items'] = [dict(row) for row in items]
    result['attachments'] = [dict(row) for row in attachments]
    result['parts'] = installs
    # Older API clients read `supplies` as [{id, name, cost, quantity}]
    result['supplies'] = [{'id': i['part_id'], 'name': i['part_name'],
                           'cost': i['unit_cost'], 'quantity': i['quantity']} for i in installs]
    return jsonify(result)


@bp.route('/api/services/search', methods=['GET'])
@api_login_required
def search_services():
    """Search service records by provider, notes or type of work"""
    params = {'q': f"%{request.args.get('q', '').lower()}%"}
    where = ' WHERE ' + SERVICE_TEXT_MATCH
    vehicle_id = request.args.get('vehicle_id')
    if vehicle_id:
        where += ' AND s.vehicle_id = :vehicle_id'
        params['vehicle_id'] = vehicle_id

    db = get_db()
    services = db.execute(SERVICE_SELECT + where + ' ORDER BY s.date DESC, s.id DESC', params).fetchall()
    db.close()
    return jsonify([_service_dict(row) for row in services])


def _json_list(data, *keys):
    """A JSON list sent as one form field (or as real JSON), looked up under
    the first of `keys` that is present; None if the request has none of them."""
    raw = None
    for key in keys:
        raw = data.get(key)
        if raw is not None:
            break
    if raw is None:
        return None
    try:
        entries = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise ApiError(f'{keys[0]} is not valid JSON')
    if not isinstance(entries, list):
        raise ApiError(f'{keys[0]} must be a list')
    return entries


def _service_fields(data):
    """Validated core fields of a service record from a form"""
    service_date = _date(data, 'date', 'Date')
    if not service_date:
        raise ApiError('Date is required')
    cost = _number(data, 'cost', 'Total bill')
    if cost is None:
        raise ApiError('Total bill is required (enter 0 if it cost nothing)')
    diy = _flag(data, 'diy')
    provider = _text(data, 'service_provider') or ('Self' if diy else None)
    if not provider:
        raise ApiError('Service provider is required')
    return {
        'date': service_date,
        'cost_cents': to_cents(cost),
        'service_provider': provider,
        'diy': 1 if diy else 0,
        'odometer': _number(data, 'odometer', 'Odometer', integer=True),
        'comments': data.get('comments', ''),
        'repairs_completed': data.get('repairs_completed', ''),
    }


def get_or_create_service_type(db, name):
    name = (name or '').strip()
    if not name:
        raise ApiError('Service type name is required')
    row = db.execute('SELECT id FROM service_types WHERE name = ? COLLATE NOCASE', (name,)).fetchone()
    if row:
        return row['id']
    return db.execute('INSERT INTO service_types (name) VALUES (?)', (name,)).lastrowid


def service_type_ids(db, service_id):
    return {row['service_type_id'] for row in db.execute(
        'SELECT service_type_id FROM service_items WHERE service_id = ?', (service_id,)).fetchall()}


def sync_service_items(db, service_id, entries):
    """Replace a service's line items with `entries`: each is {type_id} or
    {type_name} (created if new), with an optional `cost` and `notes`."""
    db.execute('DELETE FROM service_items WHERE service_id = ?', (service_id,))
    for entry in entries:
        if not isinstance(entry, dict):
            raise ApiError('Each line item must be an object')
        type_id = entry.get('type_id')
        if type_id:
            if not db.execute('SELECT 1 FROM service_types WHERE id = ?', (type_id,)).fetchone():
                raise ApiError('Unknown service type; reload and try again')
        else:
            type_id = get_or_create_service_type(db, entry.get('type_name') or entry.get('name'))
        cost = _number(entry, 'cost', 'Line item price')
        db.execute('INSERT INTO service_items (service_id, service_type_id, cost_cents, notes) VALUES (?, ?, ?, ?)',
                   (service_id, type_id, to_cents(cost), _text(entry, 'notes')))


def sync_service_parts(db, service_id, vehicle_id, service_date, odometer, entries):
    """Make the installs linked to a service match `entries`.

    Each entry is {install_id, quantity} for a part already on the service,
    or {part_id, quantity[, purchase_id]} for one being added (older clients
    send the part as `id`). Installs left out of the list are deleted, which
    returns their stock to the shelf. Installs that stay keep their warranty
    overrides and notes; only quantity, date and odometer follow the service."""
    existing = {row['id']: row for row in db.execute(
        'SELECT * FROM part_installs WHERE service_id = ?', (service_id,)).fetchall()}
    keep = {}
    additions = []
    for entry in entries:
        try:
            quantity = float(entry.get('quantity') or 0)
        except (TypeError, ValueError, AttributeError):
            raise ApiError('Part quantity must be a number')
        if quantity <= 0:
            raise ApiError('Part quantity must be greater than 0')
        install_id = entry.get('install_id')
        if install_id:
            if int(install_id) not in existing:
                raise ApiError('A part on this service no longer exists; reload and try again')
            keep[int(install_id)] = quantity
        else:
            part_id = entry.get('part_id') or entry.get('id')
            if not part_id:
                raise ApiError('Each part needs a part_id')
            additions.append((int(part_id), quantity, entry.get('purchase_id')))

    # Free stock first so a reduced or removed line can cover an added one
    for install_id in existing:
        if install_id not in keep:
            db.execute('DELETE FROM part_installs WHERE id = ?', (install_id,))
    for install_id, quantity in keep.items():
        old = existing[install_id]
        if abs(quantity - old['quantity']) > 1e-9:
            lot = purchase_with_remaining(db, old['purchase_id'])
            available = lot['remaining'] + old['quantity']
            if quantity > available + 1e-9:
                raise ApiError(f'Only {available:g} available from that purchase')
            db.execute('UPDATE part_installs SET quantity = ? WHERE id = ?', (quantity, install_id))
    db.execute('UPDATE part_installs SET install_date = ?, odometer = ? WHERE service_id = ?',
               (service_date, odometer, service_id))
    for part_id, quantity, purchase_id in additions:
        allocate_install(db, part_id, quantity, vehicle_id=vehicle_id, service_id=service_id,
                         install_date=service_date, odometer=odometer, purchase_id=purchase_id)


def _add_attachments(db, service_id, uploads):
    for path, name in uploads:
        db.execute('INSERT INTO service_attachments (service_id, file_path, original_name) VALUES (?, ?, ?)',
                   (service_id, path, name))


def _sync_receipt_path(db, service_id):
    """service_records.receipt_path mirrors the first attachment, for the
    list views and API clients that only know about one receipt"""
    db.execute('''UPDATE service_records
                  SET receipt_path = (SELECT file_path FROM service_attachments
                                      WHERE service_id = ? ORDER BY id LIMIT 1)
                  WHERE id = ?''', (service_id, service_id))


def odometer_warning(db, vehicle_id, record_date, odometer, service_id=None, fuel_id=None):
    """A message if this reading is out of step with the vehicle's other
    service and fuel records, else None. Readings feed MPG, mileage
    warranties and maintenance intervals, so a typo here matters. Pass the
    id of the record being saved so it isn't compared with itself."""
    if odometer is None:
        return None
    readings = '''SELECT date, odometer FROM service_records
                  WHERE vehicle_id = :v AND id != :s AND odometer IS NOT NULL
                  UNION ALL
                  SELECT date, odometer FROM fuel_records WHERE vehicle_id = :v AND id != :f'''
    params = {'v': vehicle_id, 's': service_id or 0, 'f': fuel_id or 0, 'd': record_date}
    earlier = db.execute(f'SELECT MAX(odometer) AS o FROM ({readings}) WHERE date < :d', params).fetchone()['o']
    later = db.execute(f'SELECT MIN(odometer) AS o FROM ({readings}) WHERE date > :d', params).fetchone()['o']
    if earlier is not None and odometer < earlier:
        return (f'Saved, but check the odometer: {odometer:,} is lower than an earlier '
                f'reading of {earlier:,}.')
    if later is not None and odometer > later:
        return (f'Saved, but check the odometer: {odometer:,} is higher than a later '
                f'reading of {later:,}.')
    return None


@bp.route('/api/services', methods=['POST'])
@api_login_required
def add_service():
    """Add new service record.

    Form fields: vehicle_id, date, cost (the total bill), service_provider
    (optional when diy is set), odometer, repairs_completed, comments, and
    JSON lists `items` (line items) and `parts`. Files: any number under
    `attachments` (the older single `receipt` field also works)."""
    data = request.form
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('Vehicle ID is required')
    fields = _service_fields(data)
    items = _json_list(data, 'items')
    parts = _json_list(data, 'parts', 'supplies')

    uploads = save_uploads('receipt', 'receipts') + save_uploads('attachments', 'receipts')
    try:
        with db_session() as db:
            cursor = db.execute('''INSERT INTO service_records
                                  (vehicle_id, date, cost_cents, service_provider, diy, odometer, comments,
                                   repairs_completed)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                               (vehicle_id, fields['date'], fields['cost_cents'], fields['service_provider'],
                                fields['diy'], fields['odometer'], fields['comments'],
                                fields['repairs_completed']))
            service_id = cursor.lastrowid
            if items:
                sync_service_items(db, service_id, items)
            if parts:
                sync_service_parts(db, service_id, vehicle_id, fields['date'], fields['odometer'], parts)
            _add_attachments(db, service_id, uploads)
            _sync_receipt_path(db, service_id)
            for type_id in service_type_ids(db, service_id):
                refresh_schedule_reminder(db, vehicle_id, type_id)
            # Logged from a reminder: tick it off. Scheduled reminders move on
            # by themselves when the service lists their type.
            reminder_id = _number(data, 'complete_reminder_id', 'Reminder', integer=True)
            if reminder_id:
                db.execute('''UPDATE service_reminders SET completed = 1
                              WHERE id = ? AND vehicle_id = ? AND schedule_id IS NULL''', (reminder_id, vehicle_id))
            warning = odometer_warning(db, vehicle_id, fields['date'], fields['odometer'], service_id=service_id)
    except Exception:
        for path, _ in uploads:
            remove_upload(path)
        raise
    return jsonify({'success': True, 'id': service_id, 'warning': warning})


@bp.route('/api/services/<int:service_id>', methods=['PUT'])
@api_login_required
def update_service(service_id):
    """Update existing service record. `items` and `parts` are left alone
    when the form doesn't send them. A file under `receipt` replaces the
    first attachment (the old single-receipt behaviour); files under
    `attachments` are added; `remove_attachments` is a JSON list of
    attachment ids to delete."""
    data = request.form
    fields = _service_fields(data)
    items = _json_list(data, 'items')
    parts = _json_list(data, 'parts', 'supplies')
    remove_ids = _json_list(data, 'remove_attachments') or []

    replacement = save_uploads('receipt', 'receipts')
    uploads = replacement + save_uploads('attachments', 'receipts')
    removed_files = []
    try:
        with db_session() as db:
            old = db.execute('SELECT vehicle_id FROM service_records WHERE id = ?', (service_id,)).fetchone()
            if not old:
                raise ApiError('Service record not found', 404)
            vehicle_id = old['vehicle_id']
            affected_types = service_type_ids(db, service_id)

            db.execute('''UPDATE service_records
                         SET date=?, cost_cents=?, service_provider=?, diy=?, odometer=?, comments=?,
                             repairs_completed=?
                         WHERE id=?''',
                      (fields['date'], fields['cost_cents'], fields['service_provider'], fields['diy'],
                       fields['odometer'], fields['comments'], fields['repairs_completed'], service_id))

            if items is not None:
                sync_service_items(db, service_id, items)
            if parts is None:
                # Form didn't mention parts: leave them on the service, but
                # keep their install date and odometer in step with it
                db.execute('UPDATE part_installs SET install_date = ?, odometer = ? WHERE service_id = ?',
                           (fields['date'], fields['odometer'], service_id))
            else:
                sync_service_parts(db, service_id, vehicle_id, fields['date'], fields['odometer'], parts)

            doomed = [int(i) for i in remove_ids]
            if replacement:
                first = db.execute('SELECT id FROM service_attachments WHERE service_id = ? ORDER BY id LIMIT 1',
                                   (service_id,)).fetchone()
                if first:
                    doomed.append(first['id'])
            for attachment_id in doomed:
                row = db.execute('SELECT file_path FROM service_attachments WHERE id = ? AND service_id = ?',
                                 (attachment_id, service_id)).fetchone()
                if row:
                    removed_files.append(row['file_path'])
                    db.execute('DELETE FROM service_attachments WHERE id = ?', (attachment_id,))
            _add_attachments(db, service_id, uploads)
            _sync_receipt_path(db, service_id)

            for type_id in affected_types | service_type_ids(db, service_id):
                refresh_schedule_reminder(db, vehicle_id, type_id)
            warning = odometer_warning(db, vehicle_id, fields['date'], fields['odometer'], service_id=service_id)
    except Exception:
        for path, _ in uploads:
            remove_upload(path)
        raise
    for path in removed_files:
        remove_upload(path)
    return jsonify({'success': True, 'warning': warning})


@bp.route('/api/services/<int:service_id>', methods=['DELETE'])
@api_login_required
def delete_service(service_id):
    """Delete a service record; the parts used on it go back on the shelf
    and any scheduled reminders fall back to the previous time it was done"""
    with db_session() as db:
        service = db.execute('SELECT vehicle_id FROM service_records WHERE id = ?', (service_id,)).fetchone()
        files = [r['file_path'] for r in db.execute(
            'SELECT file_path FROM service_attachments WHERE service_id = ?', (service_id,)).fetchall()]
        affected_types = service_type_ids(db, service_id)
        db.execute('DELETE FROM service_items WHERE service_id = ?', (service_id,))
        db.execute('DELETE FROM service_attachments WHERE service_id = ?', (service_id,))
        db.execute('DELETE FROM part_installs WHERE service_id = ?', (service_id,))
        # Legacy pre-v3 tables kept as a migration backup still reference service_records(id)
        db.execute('DELETE FROM service_supplies WHERE service_id = ?', (service_id,))
        db.execute('UPDATE supply_units SET installed_service_id = NULL WHERE installed_service_id = ?', (service_id,))
        db.execute('DELETE FROM service_records WHERE id = ?', (service_id,))
        if service:
            for type_id in affected_types:
                refresh_schedule_reminder(db, service['vehicle_id'], type_id)
    for path in files:
        remove_upload(path)
    return jsonify({'success': True})


def _interval_text(miles, months):
    parts = []
    if miles:
        parts.append(f'{miles:,} miles')
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    return ' or '.join(parts)


def last_service_of_type(db, vehicle_id, type_id):
    """The most recent time a type of work was done on a vehicle: a service
    record that lists it or, for tire rotation, an entry in the tire
    rotation log"""
    query = '''SELECT s.date, s.odometer
               FROM service_items si
               JOIN service_records s ON s.id = si.service_id
               WHERE s.vehicle_id = :v AND si.service_type_id = :t'''
    if type_id == tire_rotation_type_id(db):
        query += ' UNION ALL SELECT date, odometer FROM tire_rotations WHERE vehicle_id = :v'
    return db.execute(f'SELECT date, odometer FROM ({query}) ORDER BY date DESC, COALESCE(odometer, 0) DESC LIMIT 1',
                      {'v': vehicle_id, 't': type_id}).fetchone()


def next_due(last_date, last_odometer, interval_miles, interval_months):
    """(due_date, due_mileage) counted from the last time a service was done"""
    start = _parse_date(last_date)
    due_date = add_months(start, int(interval_months)).isoformat() if interval_months and start else None
    due_mileage = last_odometer + interval_miles if interval_miles and last_odometer is not None else None
    return due_date, due_mileage


def refresh_schedule_reminder(db, vehicle_id, type_id):
    """Bring the automatic reminder for one vehicle's scheduled service type
    in line with the service history: due one interval after the last time
    it was done. Safe to call any number of times. Called whenever a service
    with that type is added, changed or deleted, or the schedule changes.

    Reminders people create by hand have no schedule_id and are never touched."""
    schedule = db.execute('''SELECT ms.*, st.name FROM maintenance_schedules ms
                             JOIN service_types st ON st.id = ms.service_type_id
                             WHERE ms.vehicle_id = ? AND ms.service_type_id = ?''',
                          (vehicle_id, type_id)).fetchone()
    if not schedule:
        return
    open_rows = db.execute('SELECT id, due_date, due_mileage FROM service_reminders '
                           'WHERE schedule_id = ? AND completed = 0 ORDER BY id', (schedule['id'],)).fetchall()
    open_ids = [r['id'] for r in open_rows]

    last = last_service_of_type(db, vehicle_id, type_id)
    due_date, due_mileage = (None, None)
    if last:
        due_date, due_mileage = next_due(last['date'], last['odometer'],
                                         schedule['interval_miles'], schedule['interval_months'])
    if due_date is None and due_mileage is None:
        # Never logged (or nothing to count from): no baseline, no reminder
        for reminder_id in open_ids:
            db.execute('DELETE FROM service_reminders WHERE id = ?', (reminder_id,))
        return

    notes = (f"Scheduled every {_interval_text(schedule['interval_miles'], schedule['interval_months'])}. "
             f"Last done {last['date']}"
             + (f" at {last['odometer']:,} miles." if last['odometer'] is not None else '.'))
    if open_ids:
        db.execute('''UPDATE service_reminders SET service_type = ?, due_date = ?, due_mileage = ?, notes = ?
                      WHERE id = ?''', (schedule['name'], due_date, due_mileage, notes, open_ids[0]))
        if (open_rows[0]['due_date'], open_rows[0]['due_mileage']) != (due_date, due_mileage):
            # The work was done again (or the interval changed): a snooze on
            # the old due point no longer applies
            db.execute('''UPDATE service_reminders SET snoozed_until = NULL, snoozed_until_mileage = NULL
                          WHERE id = ?''', (open_ids[0],))
        for reminder_id in open_ids[1:]:
            db.execute('DELETE FROM service_reminders WHERE id = ?', (reminder_id,))
        return
    # Don't bring back one the user already ticked off for this same due point
    done = db.execute('''SELECT 1 FROM service_reminders
                         WHERE schedule_id = ? AND completed = 1 AND due_date IS ? AND due_mileage IS ?''',
                      (schedule['id'], due_date, due_mileage)).fetchone()
    if not done:
        db.execute('''INSERT INTO service_reminders
                      (vehicle_id, service_type, due_date, due_mileage, notes, completed, schedule_id)
                      VALUES (?, ?, ?, ?, ?, 0, ?)''',
                   (vehicle_id, schedule['name'], due_date, due_mileage, notes, schedule['id']))


@bp.route('/api/service-types', methods=['GET'])
@api_login_required
def get_service_types():
    """The list of service types, with how many service records use each"""
    db = get_db()
    rows = db.execute('''SELECT st.id, st.name,
                                (SELECT COUNT(*) FROM service_items si WHERE si.service_type_id = st.id) AS uses
                         FROM service_types st ORDER BY st.name COLLATE NOCASE''').fetchall()
    db.close()
    return jsonify([dict(row) for row in rows])


@bp.route('/api/service-types', methods=['POST'])
@api_login_required
def add_service_type():
    data = _payload()
    with db_session() as db:
        type_id = get_or_create_service_type(db, data.get('name'))
    return jsonify({'success': True, 'id': type_id})


@bp.route('/api/service-types/<int:type_id>', methods=['PUT'])
@api_login_required
def rename_service_type(type_id):
    name = _text(_payload(), 'name')
    if not name:
        raise ApiError('Service type name is required')
    with db_session() as db:
        if not db.execute('SELECT 1 FROM service_types WHERE id = ?', (type_id,)).fetchone():
            raise ApiError('Service type not found', 404)
        clash = db.execute('SELECT 1 FROM service_types WHERE name = ? COLLATE NOCASE AND id != ?',
                           (name, type_id)).fetchone()
        if clash:
            raise ApiError(f'There is already a service type called {name}')
        db.execute('UPDATE service_types SET name = ? WHERE id = ?', (name, type_id))
        # Scheduled reminders carry the name
        for row in db.execute('SELECT vehicle_id FROM maintenance_schedules WHERE service_type_id = ?',
                              (type_id,)).fetchall():
            refresh_schedule_reminder(db, row['vehicle_id'], type_id)
    return jsonify({'success': True})


@bp.route('/api/service-types/<int:type_id>', methods=['DELETE'])
@api_login_required
def delete_service_type(type_id):
    """Delete a service type that no service record uses"""
    with db_session() as db:
        uses = db.execute('SELECT COUNT(*) AS c FROM service_items WHERE service_type_id = ?',
                          (type_id,)).fetchone()['c']
        if uses:
            raise ApiError(f"This type is on {uses} service record{'s' if uses != 1 else ''}. "
                           'Rename it instead, or remove it from those records first.')
        db.execute('''DELETE FROM service_reminders WHERE completed = 0 AND schedule_id IN
                      (SELECT id FROM maintenance_schedules WHERE service_type_id = ?)''', (type_id,))
        db.execute('DELETE FROM maintenance_schedules WHERE service_type_id = ?', (type_id,))
        db.execute('DELETE FROM service_types WHERE id = ?', (type_id,))
    return jsonify({'success': True})


@bp.route('/api/maintenance', methods=['GET'])
@api_login_required
def get_maintenance():
    """One row per service type for a vehicle: its interval (if scheduled),
    when it was last done, when it is next due and what it has cost."""
    vehicle_id = request.args.get('vehicle_id', type=int)
    if not vehicle_id:
        raise ApiError('vehicle_id is required')
    db = get_db()
    types = db.execute('''SELECT st.id, st.name, ms.id AS schedule_id, ms.interval_miles, ms.interval_months,
                                 (SELECT COUNT(*) FROM service_items si WHERE si.service_type_id = st.id) AS uses
                          FROM service_types st
                          LEFT JOIN maintenance_schedules ms
                                 ON ms.service_type_id = st.id AND ms.vehicle_id = ?
                          ORDER BY st.name COLLATE NOCASE''', (vehicle_id,)).fetchall()
    items = db.execute(f'''SELECT si.service_type_id, si.cost_cents AS item_cents, s.id AS service_id, s.date,
                                  s.odometer, s.cost_cents AS service_cents, {PARTS_CENTS_SQL} AS parts_cents,
                                  (SELECT COUNT(*) FROM service_items x WHERE x.service_id = s.id) AS item_count
                           FROM service_items si
                           JOIN service_records s ON s.id = si.service_id
                           WHERE s.vehicle_id = ?''', (vehicle_id,)).fetchall()
    items = [dict(i) for i in items]
    # Rotations from the tire log: done, at no recorded cost
    rotation_type = tire_rotation_type_id(db)
    if rotation_type:
        for r in db.execute('SELECT id, date, odometer FROM tire_rotations WHERE vehicle_id = ?',
                            (vehicle_id,)).fetchall():
            items.append({'service_type_id': rotation_type, 'item_cents': 0, 'service_id': -r['id'],
                          'date': r['date'], 'odometer': r['odometer'], 'service_cents': 0,
                          'parts_cents': 0, 'item_count': 1})
    odometer = latest_odometer(db, vehicle_id)
    pace = driving_pace(db, vehicle_id)
    db.commit()
    db.close()

    today = datetime.now().date()
    result = []
    for t in types:
        mine = [i for i in items if i['service_type_id'] == t['id']]
        services = {i['service_id']: i for i in mine}.values()
        last = max(services, key=lambda i: (i['date'] or '', i['odometer'] or 0, i['service_id']), default=None)

        # What this type has cost: the line item's own price where one was
        # entered; the whole bill (plus parts) when it was the only thing
        # done; otherwise unknown, and the total is flagged as partial
        spent = 0
        partial = False
        for i in mine:
            if i['item_cents'] is not None:
                spent += int(i['item_cents'])
            elif i['item_count'] == 1:
                spent += int(i['service_cents'] or 0) + int(i['parts_cents'] or 0)
            else:
                partial = True

        row = {
            'type_id': t['id'], 'name': t['name'], 'uses': t['uses'],
            'schedule_id': t['schedule_id'],
            'interval_miles': t['interval_miles'], 'interval_months': t['interval_months'],
            'times_done': len(services),
            'spent': dollars(spent), 'spent_partial': partial,
            'last_date': last['date'] if last else None,
            'last_odometer': last['odometer'] if last else None,
            'days_since': None, 'miles_since': None,
            'next_due_date': None, 'next_due_mileage': None,
            'days_remaining': None, 'miles_remaining': None, 'status': None,
            'projected_date': None,
        }
        if last:
            last_date = _parse_date(last['date'])
            if last_date:
                row['days_since'] = (today - last_date).days
            if last['odometer'] is not None and odometer is not None:
                row['miles_since'] = odometer - last['odometer']
            if t['schedule_id']:
                due_date, due_mileage = next_due(last['date'], last['odometer'],
                                                 t['interval_miles'], t['interval_months'])
                row['next_due_date'], row['next_due_mileage'] = due_date, due_mileage
                row['projected_date'] = projected_date(due_mileage, odometer, pace['effective_miles_per_year'])
                overdue = soon = False
                if due_date:
                    row['days_remaining'] = (_parse_date(due_date) - today).days
                    overdue = overdue or row['days_remaining'] < 0
                    soon = soon or row['days_remaining'] <= MAINTENANCE_DUE_SOON_DAYS
                if due_mileage is not None and odometer is not None:
                    row['miles_remaining'] = due_mileage - odometer
                    overdue = overdue or row['miles_remaining'] < 0
                    soon = soon or row['miles_remaining'] <= MAINTENANCE_DUE_SOON_MILES
                if due_date or due_mileage is not None:
                    row['status'] = 'overdue' if overdue else 'due_soon' if soon else 'ok'
        result.append(row)
    return jsonify({'current_odometer': odometer, 'pace': pace, 'types': result})


@bp.route('/api/maintenance/<int:type_id>', methods=['PUT'])
@api_login_required
def set_maintenance_interval(type_id):
    """Set how often a service type is due on one vehicle: `interval_miles`
    and/or `interval_months`. Leaving both blank removes the schedule (and
    its automatic reminder)."""
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('vehicle_id is required')
    miles = _number(data, 'interval_miles', 'Miles', integer=True) or None
    months = _number(data, 'interval_months', 'Months', integer=True) or None
    with db_session() as db:
        if not db.execute('SELECT 1 FROM service_types WHERE id = ?', (type_id,)).fetchone():
            raise ApiError('Service type not found', 404)
        if not db.execute('SELECT 1 FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone():
            raise ApiError('Vehicle not found', 404)
        existing = db.execute('SELECT id FROM maintenance_schedules WHERE vehicle_id = ? AND service_type_id = ?',
                              (vehicle_id, type_id)).fetchone()
        if not miles and not months:
            if existing:
                db.execute('DELETE FROM service_reminders WHERE schedule_id = ? AND completed = 0',
                           (existing['id'],))
                db.execute('DELETE FROM maintenance_schedules WHERE id = ?', (existing['id'],))
        else:
            if existing:
                db.execute('UPDATE maintenance_schedules SET interval_miles = ?, interval_months = ? WHERE id = ?',
                           (miles, months, existing['id']))
            else:
                db.execute('''INSERT INTO maintenance_schedules
                              (vehicle_id, service_type_id, interval_miles, interval_months)
                              VALUES (?, ?, ?, ?)''', (vehicle_id, type_id, miles, months))
            refresh_schedule_reminder(db, vehicle_id, type_id)
    return jsonify({'success': True})


SERVICE_CSV_COLUMNS = ['date', 'service_provider', 'odometer', 'cost', 'service_types', 'diy',
                       'repairs_completed', 'comments']


@bp.route('/api/services/export-csv', methods=['GET'])
@api_login_required
def export_services_csv():
    """Export service records to CSV. The file can be imported back in;
    `supplies_cost` is informational and ignored on import."""
    vehicle_id = request.args.get('vehicle_id')
    query = SERVICE_SELECT
    params = ()
    if vehicle_id:
        query += ' WHERE s.vehicle_id = ?'
        params = (vehicle_id,)
    db = get_db()
    services = db.execute(query + ' ORDER BY s.date DESC, s.id DESC', params).fetchall()
    db.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(SERVICE_CSV_COLUMNS + ['supplies_cost'])
    for service in services:
        writer.writerow([
            service['date'] or '',
            service['service_provider'] or '',
            service['odometer'] or '',
            service['cost'] or 0,
            (service['service_types'] or '').replace(', ', '; '),
            'yes' if service['diy'] else '',
            service['repairs_completed'] or '',
            service['comments'] or '',
            service['supplies_cost'] or 0
        ])

    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=service_records.csv'
    return response


@bp.route('/api/services/template-csv', methods=['GET'])
@api_login_required
def download_services_template():
    """Download a CSV template for importing service records"""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(SERVICE_CSV_COLUMNS)
    # service_types: separate several with semicolons; new names are added
    writer.writerow(['2024-01-15', 'Auto Shop', '50000', '150.00', 'Oil change; Tire rotation', '',
                     'Synthetic 5W-30', 'Regular maintenance'])
    writer.writerow(['2024-03-02', '', '52100', '0', 'Wiper blades', 'yes', '', 'Did it myself'])

    output.seek(0)
    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=service_records_template.csv'
    return response


@bp.route('/api/services/import-csv', methods=['POST'])
@api_login_required
def import_services_csv():
    """Import service records from CSV. Rows that match a record already
    there (same date, provider, cost and odometer) are skipped, so importing
    the same file twice doesn't duplicate anything."""
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    vehicle_id = request.form.get('vehicle_id')
    if not vehicle_id:
        return jsonify({'error': 'Vehicle ID is required'}), 400

    try:
        # utf-8-sig drops the byte-order mark Excel puts at the start
        stream = io.StringIO(file.stream.read().decode('utf-8-sig'), newline=None)
        csv_reader = csv.DictReader(stream)

        db = get_db()
        imported_count = 0
        skipped_count = 0
        errors = []
        affected_types = set()

        for row_num, row in enumerate(csv_reader, start=2):  # Start at 2 because of header
            try:
                row = {(k or '').strip(): (v or '').strip() for k, v in row.items()}
                diy = row.get('diy', '').lower() in ('yes', 'y', 'true', '1')
                provider = row.get('service_provider') or ('Self' if diy else '')
                if not row.get('date') or not provider:
                    errors.append(f"Row {row_num}: Missing required fields (date or service_provider)")
                    continue
                if _parse_date(row['date']) is None:
                    errors.append(f"Row {row_num}: Invalid date format (use YYYY-MM-DD)")
                    continue
                odometer = int(float(row['odometer'])) if row.get('odometer') else None
                cost_cents = to_cents(row.get('cost') or 0)

                duplicate = db.execute('''SELECT 1 FROM service_records
                                          WHERE vehicle_id = ? AND date = ? AND service_provider = ?
                                            AND cost_cents = ? AND odometer IS ?''',
                                       (vehicle_id, row['date'], provider, cost_cents, odometer)).fetchone()
                if duplicate:
                    skipped_count += 1
                    continue

                cursor = db.execute('''
                    INSERT INTO service_records
                    (vehicle_id, date, service_provider, diy, odometer, cost_cents, repairs_completed, comments)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (vehicle_id, row['date'], provider, 1 if diy else 0, odometer, cost_cents,
                      row.get('repairs_completed', ''), row.get('comments', '')))
                for name in filter(None, (n.strip() for n in row.get('service_types', '').split(';'))):
                    type_id = get_or_create_service_type(db, name)
                    db.execute('INSERT INTO service_items (service_id, service_type_id) VALUES (?, ?)',
                               (cursor.lastrowid, type_id))
                    affected_types.add(type_id)
                imported_count += 1

            except Exception as e:
                errors.append(f"Row {row_num}: {str(e)}")

        for type_id in affected_types:
            refresh_schedule_reminder(db, int(vehicle_id), type_id)
        db.commit()
        db.close()

        return jsonify({
            'success': True,
            'imported': imported_count,
            'skipped': skipped_count,
            'errors': errors
        })

    except Exception as e:
        return jsonify({'error': f'Failed to import CSV: {str(e)}'}), 400
