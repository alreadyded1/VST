"""Parts shelf, purchases, installs, and warranty tracking routes and helpers."""

import csv
import io
from datetime import datetime

from flask import Blueprint, jsonify, make_response, request

from vst.auth import api_login_required
from vst.db import ACTIVE_VEHICLE, db_session, get_db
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
)
from vst.fuel_math import latest_odometer
from vst.money import dollars, to_cents

bp = Blueprint('parts', __name__)


WARRANTY_EXPIRING_DAYS = 30


WARRANTY_EXPIRING_MILES = 1000


PURCHASE_SELECT = '''
    SELECT pp.*, pp.unit_cost_cents / 100.0 AS unit_cost,
           COALESCE((SELECT SUM(quantity) FROM part_installs WHERE purchase_id = pp.id), 0) AS installed
    FROM part_purchases pp
'''


INSTALL_SELECT = '''
    SELECT pi.*, pp.part_id, pp.unit_cost_cents / 100.0 AS unit_cost, pp.purchase_date, pp.supplier,
           pp.receipt_path,
           pp.warranty_months, pp.warranty_miles, pp.warranty_lifetime, pp.warranty_starts,
           p.name AS part_name, p.part_number, p.brand,
           v.nickname AS vehicle_nickname, v.year AS vehicle_year,
           v.manufacturer AS vehicle_manufacturer, v.model AS vehicle_model
    FROM part_installs pi
    JOIN part_purchases pp ON pp.id = pi.purchase_id
    JOIN parts p ON p.id = pp.part_id
    LEFT JOIN vehicle v ON v.id = pi.vehicle_id
'''


def warranty_info(terms, install_date=None, odometer=None, start_date_override=None,
                  start_mileage_override=None, current_odometer=None, today=None):
    """Work out where a warranty stands, or None if the purchase has none.

    `terms` is a part_purchases row. The clock starts on the install date
    (and install odometer) unless the purchase says it starts at purchase,
    or the install carries an explicit override. A warranty with both a time
    and a mileage limit ends at whichever comes first.

    status is 'lifetime', 'active', 'expiring' or 'expired'."""
    lifetime = bool(terms['warranty_lifetime'])
    months = terms['warranty_months']
    miles = terms['warranty_miles']
    if not lifetime and not months and not miles:
        return None

    at_purchase = terms['warranty_starts'] == 'purchase'
    start_text = (start_date_override
                  or (terms['purchase_date'] if at_purchase else None)
                  or install_date)
    start_mileage = start_mileage_override if start_mileage_override is not None else odometer
    info = {
        'status': 'lifetime' if lifetime else 'active',
        'lifetime': lifetime,
        'months': None if lifetime else months,
        'miles': None if lifetime else miles,
        'starts': 'purchase' if at_purchase else 'install',
        'start_date': start_text,
        'expires_on': None,
        'days_remaining': None,
        'start_mileage': start_mileage,
        'expires_at_mileage': None,
        'miles_remaining': None,
    }
    if lifetime:
        return info

    expired = expiring = False
    start = _parse_date(start_text)
    if months and start:
        expires = add_months(start, int(months))
        days = (expires - (today or datetime.now().date())).days
        info['expires_on'] = expires.isoformat()
        info['days_remaining'] = days
        expired = expired or days < 0
        expiring = expiring or days <= WARRANTY_EXPIRING_DAYS
    if miles and start_mileage is not None:
        info['expires_at_mileage'] = start_mileage + miles
        if current_odometer is not None:
            remaining = start_mileage + miles - current_odometer
            info['miles_remaining'] = remaining
            expired = expired or remaining < 0
            expiring = expiring or remaining <= WARRANTY_EXPIRING_MILES
    info['status'] = 'expired' if expired else 'expiring' if expiring else 'active'
    return info


def _purchase_dict(row):
    purchase = dict(row)
    purchase['remaining'] = round(purchase['quantity'] - purchase['installed'], 4)
    # Stock still on the shelf only has a running warranty when the clock
    # started at purchase; otherwise it starts when the part is installed
    purchase['shelf_warranty'] = (warranty_info(row) if row['warranty_starts'] == 'purchase' else None)
    return purchase


def load_purchases(db, where='', params=()):
    """Purchases with their remaining stock, oldest first (the order stock is
    drawn in). Undated purchases count as oldest."""
    rows = db.execute(f"{PURCHASE_SELECT} {('WHERE ' + where) if where else ''} "
                      "ORDER BY COALESCE(pp.purchase_date, ''), pp.id", params).fetchall()
    return [_purchase_dict(row) for row in rows]


def purchase_with_remaining(db, purchase_id):
    purchases = load_purchases(db, 'pp.id = ?', (purchase_id,))
    if not purchases:
        raise ApiError('Purchase not found', 404)
    return purchases[0]


def load_installs(db, where='', params=()):
    """Installs with part, vehicle and warranty details, newest first"""
    rows = db.execute(f"{INSTALL_SELECT} {('WHERE ' + where) if where else ''} "
                      "ORDER BY COALESCE(pi.install_date, '') DESC, pi.id DESC", params).fetchall()
    odometers = {}
    installs = []
    for row in rows:
        vehicle_id = row['vehicle_id']
        if vehicle_id is not None and vehicle_id not in odometers:
            odometers[vehicle_id] = latest_odometer(db, vehicle_id)
        if row['vehicle_manufacturer'] is None:
            vehicle_name = 'Deleted vehicle'
        else:
            vehicle_name = row['vehicle_nickname'] or \
                f"{row['vehicle_year']} {row['vehicle_manufacturer']} {row['vehicle_model']}"
        installs.append({
            'id': row['id'],
            'install_id': row['id'],
            'purchase_id': row['purchase_id'],
            'part_id': row['part_id'],
            'part_name': row['part_name'],
            'part_number': row['part_number'],
            'brand': row['brand'],
            'vehicle_id': vehicle_id,
            'vehicle_name': vehicle_name,
            'service_id': row['service_id'],
            'quantity': row['quantity'],
            'unit_cost': row['unit_cost'],
            'install_date': row['install_date'],
            'odometer': row['odometer'],
            'removed_date': row['removed_date'],
            'notes': row['notes'],
            'warranty_start_date': row['warranty_start_date'],
            'warranty_start_mileage': row['warranty_start_mileage'],
            'purchase_date': row['purchase_date'],
            'supplier': row['supplier'],
            'receipt_path': row['receipt_path'],
            'warranty': warranty_info(row, row['install_date'], row['odometer'],
                                      row['warranty_start_date'], row['warranty_start_mileage'],
                                      odometers.get(vehicle_id)),
        })
    return installs


def build_parts(db, part_id=None):
    """Every part (or one) with its purchases, installs and derived totals"""
    if part_id is None:
        parts = db.execute('SELECT * FROM parts ORDER BY name COLLATE NOCASE, id').fetchall()
        purchases = load_purchases(db)
        installs = load_installs(db)
    else:
        parts = db.execute('SELECT * FROM parts WHERE id = ?', (part_id,)).fetchall()
        purchases = load_purchases(db, 'pp.part_id = ?', (part_id,))
        installs = load_installs(db, 'pp.part_id = ?', (part_id,))

    result = []
    for row in parts:
        part = dict(row)
        lots = [p for p in purchases if p['part_id'] == part['id']]
        fitted = [i for i in installs if i['part_id'] == part['id']]
        current = [i for i in fitted if not i['removed_date']]
        in_stock = round(sum(p['remaining'] for p in lots), 4)
        next_lot = next((p for p in lots if p['remaining'] > 1e-9), None)

        warranty = {'lifetime': 0, 'active': 0, 'expiring': 0, 'expired': 0, 'next_expiry': None}
        for install in current:
            w = install['warranty']
            if not w:
                continue
            warranty[w['status']] += 1
            if w['status'] in ('active', 'expiring') and w['expires_on'] and \
                    (warranty['next_expiry'] is None or w['expires_on'] < warranty['next_expiry']):
                warranty['next_expiry'] = w['expires_on']

        part.update({
            'purchases': lots,
            'installs': fitted,
            'in_stock': in_stock,
            # `quantity` and `cost` keep the names older API clients read
            'quantity': in_stock,
            'cost': (next_lot or (lots[-1] if lots else {})).get('unit_cost', 0),
            'stock_value': dollars(sum(round(p['remaining'] * p['unit_cost_cents']) for p in lots)),
            'installed': round(sum(i['quantity'] for i in current), 4),
            'low_stock': part['reorder_threshold'] is not None and in_stock <= part['reorder_threshold'],
            'warranty': warranty,
        })
        result.append(part)
    return result


def add_reorder_reminder(db, vehicle_id, name, part_number, in_stock):
    """Add a "Re-order <part>" reminder unless an open one already exists, so
    repeated use of a part that is already low doesn't pile up duplicates."""
    service_type = f"Re-order {name}" + (f" ({part_number})" if part_number else '')
    exists = db.execute('''SELECT 1 FROM service_reminders
                           WHERE vehicle_id = ? AND service_type = ? AND completed = 0''',
                        (vehicle_id, service_type)).fetchone()
    if not exists:
        db.execute('''INSERT INTO service_reminders (vehicle_id, service_type, notes, completed)
                      VALUES (?, ?, ?, 0)''',
                   (vehicle_id, service_type,
                    f'Stock is down to {in_stock:g}. Consider re-ordering soon.'))


def allocate_install(db, part_id, quantity, vehicle_id, install_date, service_id=None, odometer=None,
                     purchase_id=None, notes=None, warranty_start_date=None, warranty_start_mileage=None):
    """Take `quantity` of a part off the shelf and record it as installed.

    Stock is drawn from the oldest purchase first, so one request can become
    several installs when it spans purchases (each keeps its own cost and
    warranty terms). Pass `purchase_id` to draw from one purchase only.
    Returns the new install ids."""
    part = db.execute('SELECT * FROM parts WHERE id = ?', (part_id,)).fetchone()
    if not part:
        raise ApiError('Part not found', 404)
    lots = [p for p in load_purchases(db, 'pp.part_id = ?', (part_id,)) if p['remaining'] > 1e-9]
    in_stock = sum(p['remaining'] for p in lots)
    if purchase_id:
        lots = [p for p in lots if p['id'] == int(purchase_id)]
    available = sum(p['remaining'] for p in lots)
    if quantity > available + 1e-9:
        where = ' from that purchase' if purchase_id else ' in stock'
        raise ApiError(f"Only {available:g} of {part['name']}{where}")

    install_ids = []
    left = quantity
    for lot in lots:
        if left <= 1e-9:
            break
        take = min(lot['remaining'], left)
        cursor = db.execute('''INSERT INTO part_installs
                               (purchase_id, vehicle_id, service_id, quantity, install_date, odometer,
                                warranty_start_date, warranty_start_mileage, notes)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                            (lot['id'], vehicle_id, service_id, take, install_date, odometer,
                             warranty_start_date, warranty_start_mileage, notes))
        install_ids.append(cursor.lastrowid)
        left -= take

    remaining = round(in_stock - quantity, 4)
    if part['reorder_threshold'] is not None and remaining <= part['reorder_threshold'] and vehicle_id:
        add_reorder_reminder(db, vehicle_id, part['name'], part['part_number'], remaining)
    return install_ids


def _part_fields(data):
    name = _text(data, 'name')
    if not name:
        raise ApiError('Part name is required')
    return (name, _text(data, 'part_number'), _text(data, 'brand'), _text(data, 'category'),
            _text(data, 'location'), _text(data, 'notes'),
            _number(data, 'reorder_threshold', 'Re-order level'))


def _purchase_fields(data, notes_key='notes'):
    quantity = _number(data, 'quantity', 'Quantity')
    if not quantity:
        raise ApiError('Quantity must be greater than 0')
    unit_cost = _number(data, 'unit_cost', 'Cost per unit')
    if unit_cost is None:
        unit_cost = _number(data, 'cost', 'Cost per unit') or 0
    lifetime = _flag(data, 'warranty_lifetime')
    starts = _text(data, 'warranty_starts') or 'install'
    if starts not in ('install', 'purchase'):
        raise ApiError('Warranty must start at install or at purchase')
    return {
        'purchase_date': _date(data, 'purchase_date', 'Purchase date'),
        'supplier': _text(data, 'supplier'),
        'condition': _text(data, 'condition') or 'New',
        'quantity': quantity,
        'unit_cost': unit_cost,
        'warranty_months': None if lifetime else (_number(data, 'warranty_months', 'Warranty months', integer=True) or None),
        'warranty_miles': None if lifetime else (_number(data, 'warranty_miles', 'Warranty miles', integer=True) or None),
        'warranty_lifetime': 1 if lifetime else 0,
        'warranty_starts': starts,
        'notes': _text(data, notes_key),
    }


def _insert_purchase(db, part_id, fields, receipt_path):
    cursor = db.execute('''INSERT INTO part_purchases
                           (part_id, purchase_date, supplier, condition, quantity, unit_cost_cents, receipt_path,
                            warranty_months, warranty_miles, warranty_lifetime, warranty_starts, notes)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (part_id, fields['purchase_date'], fields['supplier'], fields['condition'],
                         fields['quantity'], to_cents(fields['unit_cost']), receipt_path,
                         fields['warranty_months'], fields['warranty_miles'], fields['warranty_lifetime'],
                         fields['warranty_starts'], fields['notes']))
    return cursor.lastrowid


def _unreferenced_receipts(db, paths):
    """Of `paths`, those no purchase points at any more. Purchases migrated
    from one old supply can share a receipt file, so it is only deleted once
    the last of them lets go of it."""
    return [path for path in set(paths) if path and not db.execute(
        'SELECT 1 FROM part_purchases WHERE receipt_path = ?', (path,)).fetchone()]


@bp.route('/api/parts', methods=['GET'])
@api_login_required
def get_parts():
    """Every part on the shelf with its purchases, installs and totals"""
    db = get_db()
    parts = build_parts(db)
    db.close()
    return jsonify(parts)


@bp.route('/api/parts/<int:part_id>', methods=['GET'])
@api_login_required
def get_part(part_id):
    db = get_db()
    parts = build_parts(db, part_id)
    db.close()
    if not parts:
        return jsonify({'error': 'Part not found'}), 404
    return jsonify(parts[0])


@bp.route('/api/parts', methods=['POST'])
@api_login_required
def add_part():
    """Add a part. If the form also carries a quantity, the first purchase is
    recorded with it (same fields as POST /api/parts/<id>/purchases, except
    its notes field is `purchase_notes`)."""
    data = _payload()
    part = _part_fields(data)
    purchase = _purchase_fields(data, 'purchase_notes') if _text(data, 'quantity') else None
    receipt_path = save_upload('receipt', 'receipts') if purchase else None
    try:
        with db_session() as db:
            cursor = db.execute('''INSERT INTO parts (name, part_number, brand, category, location, notes,
                                                      reorder_threshold)
                                   VALUES (?, ?, ?, ?, ?, ?, ?)''', part)
            part_id = cursor.lastrowid
            purchase_id = _insert_purchase(db, part_id, purchase, receipt_path) if purchase else None
    except Exception:
        remove_upload(receipt_path)
        raise
    return jsonify({'success': True, 'id': part_id, 'purchase_id': purchase_id})


@bp.route('/api/parts/<int:part_id>', methods=['PUT'])
@api_login_required
def update_part(part_id):
    """Edit what a part is. Stock and warranty live on its purchases."""
    part = _part_fields(_payload())
    with db_session() as db:
        cursor = db.execute('''UPDATE parts SET name=?, part_number=?, brand=?, category=?, location=?,
                                                notes=?, reorder_threshold=?
                               WHERE id=?''', part + (part_id,))
        if cursor.rowcount == 0:
            raise ApiError('Part not found', 404)
    return jsonify({'success': True})


@bp.route('/api/parts/<int:part_id>', methods=['DELETE'])
@api_login_required
def delete_part(part_id):
    """Delete a part and its purchases; blocked while any of it is installed,
    since service history and warranties would point at a missing part"""
    with db_session() as db:
        if not db.execute('SELECT 1 FROM parts WHERE id = ?', (part_id,)).fetchone():
            raise ApiError('Part not found', 404)
        used = db.execute('''SELECT COUNT(*) AS c FROM part_installs pi
                             JOIN part_purchases pp ON pp.id = pi.purchase_id
                             WHERE pp.part_id = ?''', (part_id,)).fetchone()['c']
        if used:
            raise ApiError('This part has been installed on a vehicle. Remove those installs '
                           '(or take it off the service records) before deleting it.')
        receipts = [r['receipt_path'] for r in db.execute(
            'SELECT receipt_path FROM part_purchases WHERE part_id = ?', (part_id,)).fetchall()]
        db.execute('DELETE FROM part_purchases WHERE part_id = ?', (part_id,))
        db.execute('DELETE FROM parts WHERE id = ?', (part_id,))
        orphaned = _unreferenced_receipts(db, receipts)
    for path in orphaned:
        remove_upload(path)
    return jsonify({'success': True})


@bp.route('/api/parts/<int:part_id>/purchases', methods=['POST'])
@api_login_required
def add_part_purchase(part_id):
    """Record buying more of a part. `unit_cost` is per unit; warranty terms
    are `warranty_months`, `warranty_miles` or `warranty_lifetime`, and
    `warranty_starts` is 'install' (default) or 'purchase'."""
    fields = _purchase_fields(_payload())
    receipt_path = save_upload('receipt', 'receipts')
    try:
        with db_session() as db:
            if not db.execute('SELECT 1 FROM parts WHERE id = ?', (part_id,)).fetchone():
                raise ApiError('Part not found', 404)
            purchase_id = _insert_purchase(db, part_id, fields, receipt_path)
    except Exception:
        remove_upload(receipt_path)
        raise
    return jsonify({'success': True, 'id': purchase_id})


@bp.route('/api/part-purchases/<int:purchase_id>', methods=['PUT'])
@api_login_required
def update_part_purchase(purchase_id):
    fields = _purchase_fields(_payload())
    receipt_path = save_upload('receipt', 'receipts')
    try:
        with db_session() as db:
            old = purchase_with_remaining(db, purchase_id)
            if fields['quantity'] < old['installed'] - 1e-9:
                raise ApiError(f"{old['installed']:g} from this purchase are already installed; "
                               'the quantity cannot be lower than that')
            # A new upload replaces the receipt; otherwise keep the current one
            db.execute('''UPDATE part_purchases
                          SET purchase_date=?, supplier=?, condition=?, quantity=?, unit_cost_cents=?,
                              receipt_path=COALESCE(?, receipt_path), warranty_months=?, warranty_miles=?,
                              warranty_lifetime=?, warranty_starts=?, notes=?
                          WHERE id=?''',
                       (fields['purchase_date'], fields['supplier'], fields['condition'], fields['quantity'],
                        to_cents(fields['unit_cost']), receipt_path, fields['warranty_months'], fields['warranty_miles'],
                        fields['warranty_lifetime'], fields['warranty_starts'], fields['notes'], purchase_id))
            orphaned = _unreferenced_receipts(db, [old['receipt_path']]) if receipt_path else []
    except Exception:
        remove_upload(receipt_path)
        raise
    for path in orphaned:
        remove_upload(path)
    return jsonify({'success': True})


@bp.route('/api/part-purchases/<int:purchase_id>', methods=['DELETE'])
@api_login_required
def delete_part_purchase(purchase_id):
    """Delete a purchase; blocked once any of it has been installed"""
    with db_session() as db:
        old = purchase_with_remaining(db, purchase_id)
        if old['installed'] > 1e-9:
            raise ApiError('Some of this purchase has been installed. Remove those installs first.')
        db.execute('DELETE FROM part_purchases WHERE id = ?', (purchase_id,))
        orphaned = _unreferenced_receipts(db, [old['receipt_path']])
    for path in orphaned:
        remove_upload(path)
    return jsonify({'success': True})


@bp.route('/api/parts/<int:part_id>/installs', methods=['POST'])
@api_login_required
def add_part_install(part_id):
    """Install a part on a vehicle without a service record (parts used on a
    service are sent with the service instead)"""
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    quantity = _number(data, 'quantity', 'Quantity')
    install_date = _date(data, 'install_date', 'Install date')
    if not vehicle_id:
        raise ApiError('Choose the vehicle this was installed on')
    if not quantity:
        raise ApiError('Quantity must be greater than 0')
    if not install_date:
        raise ApiError('Install date is required')
    with db_session() as db:
        if not db.execute('SELECT 1 FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone():
            raise ApiError('Vehicle not found', 404)
        install_ids = allocate_install(
            db, part_id, quantity, vehicle_id=vehicle_id, install_date=install_date,
            odometer=_number(data, 'odometer', 'Odometer', integer=True),
            purchase_id=_number(data, 'purchase_id', 'Purchase', integer=True),
            notes=_text(data, 'notes'),
            warranty_start_date=_date(data, 'warranty_start_date', 'Warranty start date'),
            warranty_start_mileage=_number(data, 'warranty_start_mileage', 'Warranty start mileage', integer=True))
    return jsonify({'success': True, 'ids': install_ids})


@bp.route('/api/part-installs/<int:install_id>', methods=['PUT'])
@api_login_required
def update_part_install(install_id):
    """Edit an install: mark it removed, add notes, or override when its
    warranty started. Quantity, date and odometer can only be changed here
    for installs that aren't on a service record; otherwise they follow it."""
    data = _payload()
    with db_session() as db:
        old = db.execute('SELECT * FROM part_installs WHERE id = ?', (install_id,)).fetchone()
        if not old:
            raise ApiError('Install not found', 404)

        quantity, install_date, odometer = old['quantity'], old['install_date'], old['odometer']
        if not old['service_id']:
            if 'quantity' in data:
                quantity = _number(data, 'quantity', 'Quantity')
                if not quantity:
                    raise ApiError('Quantity must be greater than 0')
                available = purchase_with_remaining(db, old['purchase_id'])['remaining'] + old['quantity']
                if quantity > available + 1e-9:
                    raise ApiError(f'Only {available:g} available from that purchase')
            if 'install_date' in data:
                install_date = _date(data, 'install_date', 'Install date')
            if 'odometer' in data:
                odometer = _number(data, 'odometer', 'Odometer', integer=True)

        db.execute('''UPDATE part_installs
                      SET quantity=?, install_date=?, odometer=?, removed_date=?, notes=?,
                          warranty_start_date=?, warranty_start_mileage=?
                      WHERE id=?''',
                   (quantity, install_date, odometer,
                    _date(data, 'removed_date', 'Removed date'), _text(data, 'notes'),
                    _date(data, 'warranty_start_date', 'Warranty start date'),
                    _number(data, 'warranty_start_mileage', 'Warranty start mileage', integer=True),
                    install_id))
    return jsonify({'success': True})


@bp.route('/api/part-installs/<int:install_id>', methods=['DELETE'])
@api_login_required
def delete_part_install(install_id):
    """Undo an install, returning its quantity to the shelf. To record that a
    part came off the vehicle, set its removed date instead."""
    with db_session() as db:
        old = db.execute('SELECT service_id FROM part_installs WHERE id = ?', (install_id,)).fetchone()
        if not old:
            raise ApiError('Install not found', 404)
        if old['service_id']:
            raise ApiError('This part was used on a service record. Edit that service to remove it.')
        db.execute('DELETE FROM part_installs WHERE id = ?', (install_id,))
    return jsonify({'success': True})


WARRANTY_STATUS_ORDER = {'expiring': 0, 'active': 1, 'lifetime': 2, 'expired': 3}


@bp.route('/api/warranties', methods=['GET'])
@api_login_required
def get_warranties():
    """Warranties on parts currently installed, soonest to expire first.
    Optional `vehicle_id` limits the list to one vehicle."""
    vehicle_id = request.args.get('vehicle_id', type=int)
    where = 'pi.removed_date IS NULL'
    params = ()
    if vehicle_id:
        where += ' AND pi.vehicle_id = ?'
        params = (vehicle_id,)
    db = get_db()
    installs = [i for i in load_installs(db, where, params) if i['warranty']]
    db.close()
    installs.sort(key=lambda i: (WARRANTY_STATUS_ORDER[i['warranty']['status']],
                                 i['warranty']['expires_on'] or '9999',
                                 i['warranty']['miles_remaining'] if i['warranty']['miles_remaining'] is not None else float('inf')))
    return jsonify(installs)


@bp.route('/api/parts/export-csv', methods=['GET'])
@api_login_required
def export_parts_csv():
    """Export the parts shelf to CSV"""
    db = get_db()
    parts = build_parts(db)
    db.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['name', 'part_number', 'brand', 'category', 'location', 'in_stock',
                     'stock_value', 'installed', 'reorder_threshold', 'notes'])
    for part in parts:
        writer.writerow([
            part['name'],
            part['part_number'] or '',
            part['brand'] or '',
            part['category'] or '',
            part['location'] or '',
            part['in_stock'],
            part['stock_value'],
            part['installed'],
            part['reorder_threshold'] if part['reorder_threshold'] is not None else '',
            part['notes'] or ''
        ])

    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=parts.csv'
    return response
