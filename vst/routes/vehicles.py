"""Vehicle CRUD, overview/details, specs, ordering, sold status, and NHTSA endpoints."""

import json
import sqlite3
from datetime import datetime, timezone
from urllib.parse import quote

import requests
from flask import Blueprint, jsonify, request

from vst.auth import _api_user, api_admin_required, api_login_required
from vst.db import (
    ACTIVE_VEHICLE,
    PARTS_CENTS_SQL,
    VEHICLE_ORDER,
    db_session,
    get_db,
    is_sold,
)
from vst.extensions import (
    ApiError,
    _date,
    _number,
    _payload,
    _text,
    remove_upload,
    save_upload,
)
from vst.fuel_math import latest_odometer, weighted_avg_mpg
from vst.money import dollars, to_cents
from vst.nhtsa import NHTSA_HEADERS, _fetch_recalls, fetch_recalls_list, recall_status
from vst.ownership import _require_vehicle, ownership_summary
from vst.routes.dashboard import _spend_cents, _vehicle_name, vehicle_attention
from vst.routes.parts import load_installs
from vst.routes.services import SERVICE_SELECT
from vst.routes.tires import _tire_dict

bp = Blueprint('vehicles', __name__)


def user_default_vehicle(db, user_id):
    row = db.execute('SELECT default_vehicle_id FROM users WHERE id = ?', (user_id,)).fetchone()
    return row['default_vehicle_id'] if row else None


def spec_values(db, vehicle_id):
    """Every spec field, in order, with this vehicle's value or None"""
    return [dict(r) for r in db.execute('''SELECT f.id AS field_id, f.name, s.value
                                            FROM spec_fields f
                                            LEFT JOIN vehicle_specs s ON s.field_id = f.id AND s.vehicle_id = ?
                                            ORDER BY COALESCE(f.position, 1000000), f.id''', (vehicle_id,)).fetchall()]


def vehicle_card(db, vehicle, today, default_id):
    """The facts shown for a vehicle on the Vehicles page"""
    s = ownership_summary(db, vehicle['id'], today)
    spend_year = today.replace(month=1, day=1).isoformat()
    items = [] if is_sold(vehicle) else vehicle_attention(db, vehicle, today)
    last_service = db.execute('SELECT MAX(date) AS d FROM service_records WHERE vehicle_id = ?',
                              (vehicle['id'],)).fetchone()['d']
    return {
        'id': vehicle['id'],
        'name': _vehicle_name(vehicle),
        'description': f"{vehicle['year']} {vehicle['manufacturer']} {vehicle['model']}",
        'nickname': vehicle['nickname'],
        'year': vehicle['year'], 'manufacturer': vehicle['manufacturer'], 'model': vehicle['model'],
        'engine': vehicle['engine'], 'vin': vehicle['vin'], 'picture': vehicle['picture'],
        'status': vehicle['status'] or 'active',
        'sold_date': vehicle['sold_date'],
        'sale_price': dollars(vehicle['sale_price_cents']),
        'is_default': vehicle['id'] == default_id,
        'current_odometer': latest_odometer(db, vehicle['id']),
        'avg_mpg': weighted_avg_mpg(db, vehicle['id']),
        'last_service': last_service,
        'spent_this_year': dollars(_spend_cents(db, spend_year, vehicle['id'])['total']),
        'total_cost': s['total'],
        'cost_per_mile': s['cost_per_mile'],
        'overdue': sum(1 for i in items if i['severity'] == 'overdue'),
        'soon': sum(1 for i in items if i['severity'] == 'soon'),
        'recalls': recall_status(db, vehicle),
    }


def _spec_field_name(db, data, exclude_id=None):
    name = _text(data, 'name')
    if not name:
        raise ApiError('Field name is required')
    if len(name) > 60:
        raise ApiError('Keep the field name under 60 characters')
    clash = db.execute('SELECT 1 FROM spec_fields WHERE name = ? COLLATE NOCASE AND id != ?',
                       (name, exclude_id or 0)).fetchone()
    if clash:
        raise ApiError(f'There is already a field called {name}')
    return name


@bp.route('/api/vehicles/summary', methods=['GET'])
@api_login_required
def get_vehicles_summary():
    """Per-vehicle totals for the Vehicles page, computed in SQL instead of
    shipping every service and fuel record to the browser. Optional `year`
    (defaults to the current year) selects the year-to-date window."""
    year = str(request.args.get('year', type=int) or datetime.now().year)
    db = get_db()
    rows = db.execute('''
        SELECT v.id,
               (SELECT COUNT(*) FROM service_records s WHERE s.vehicle_id = v.id) AS service_count,
               (SELECT MAX(date) FROM service_records s WHERE s.vehicle_id = v.id) AS last_service,
               (SELECT COUNT(*) FROM fuel_records f WHERE f.vehicle_id = v.id) AS fuel_record_count,
               (SELECT MAX(date) FROM fuel_records f WHERE f.vehicle_id = v.id) AS last_fuel,
               (SELECT COALESCE(SUM(cost_cents), 0) FROM fuel_records f WHERE f.vehicle_id = v.id) AS total_fuel_cents,
               (SELECT COALESCE(SUM(cost_cents), 0) FROM fuel_records f
                 WHERE f.vehicle_id = v.id AND strftime('%Y', f.date) = :year) AS ytd_fuel_cents,
               (SELECT COALESCE(SUM(purchase_price_cents), 0) FROM tires t WHERE t.vehicle_id = v.id) AS total_tire_cents,
               (SELECT COALESCE(SUM(purchase_price_cents), 0) FROM tires t
                 WHERE t.vehicle_id = v.id AND strftime('%Y', t.purchase_date) = :year) AS ytd_tire_cents
        FROM vehicle v
    ''', {'year': year}).fetchall()

    # Service cost = labor/shop cost + parts used, per service
    service_costs = db.execute(f'''
        SELECT s.vehicle_id,
               SUM(s.cost_cents + {PARTS_CENTS_SQL}) AS total,
               SUM(CASE WHEN strftime('%Y', s.date) = :year
                        THEN s.cost_cents + {PARTS_CENTS_SQL} ELSE 0 END) AS ytd
        FROM service_records s
        GROUP BY s.vehicle_id
    ''', {'year': year}).fetchall()
    service_costs = {r['vehicle_id']: r for r in service_costs}

    summary = {}
    for r in rows:
        sc = service_costs.get(r['id'])
        total_service = int(sc['total']) if sc else 0
        ytd_service = int(sc['ytd']) if sc else 0
        total_fuel, ytd_fuel = int(r['total_fuel_cents']), int(r['ytd_fuel_cents'])
        total_tires, ytd_tires = int(r['total_tire_cents']), int(r['ytd_tire_cents'])
        summary[r['id']] = {
            'service_count': r['service_count'],
            'fuel_record_count': r['fuel_record_count'],
            'last_service': r['last_service'],
            'last_fuel': r['last_fuel'],
            'current_odometer': latest_odometer(db, r['id']),
            'avg_mpg': weighted_avg_mpg(db, r['id']),
            'total_service_cost': dollars(total_service),
            'total_fuel_cost': dollars(total_fuel),
            'total_tire_cost': dollars(total_tires),
            'total_all_time_cost': dollars(total_service + total_fuel + total_tires),
            'ytd_service_cost': dollars(ytd_service),
            'ytd_fuel_cost': dollars(ytd_fuel),
            'ytd_tire_cost': dollars(ytd_tires),
            'ytd_total_cost': dollars(ytd_service + ytd_fuel + ytd_tires),
        }
    db.close()
    return jsonify(summary)


@bp.route('/api/vehicles', methods=['GET'])
@api_login_required
def get_vehicles():
    """Get all vehicles"""
    db = get_db()
    vehicles = db.execute(f'SELECT * FROM vehicle {VEHICLE_ORDER}').fetchall()
    db.close()
    return jsonify([dict(row, status=row['status'] or 'active') for row in vehicles])


@bp.route('/api/vehicle/<int:vehicle_id>', methods=['GET'])
@api_login_required
def get_vehicle(vehicle_id):
    """Get specific vehicle profile"""
    db = get_db()
    vehicle = db.execute('SELECT * FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    db.close()
    if vehicle:
        return jsonify(dict(vehicle))
    return jsonify(None)


@bp.route('/api/vehicle', methods=['POST'])
@api_login_required
def add_vehicle():
    """Add new vehicle"""
    data = request.form
    picture_path = save_upload('picture', 'vehicles')

    db = get_db()
    position = db.execute('SELECT COALESCE(MAX(sort_order), -1) + 1 AS p FROM vehicle').fetchone()['p']
    cursor = db.execute('''INSERT INTO vehicle (manufacturer, model, year, engine, vin, nickname, picture, sort_order)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
              (data['manufacturer'], data['model'], data['year'],
               data.get('engine', ''), data.get('vin', ''), data.get('nickname', ''),
               picture_path, position))
    vehicle_id = cursor.lastrowid
    db.commit()
    db.close()
    return jsonify({'success': True, 'id': vehicle_id})


@bp.route('/api/vehicle/<int:vehicle_id>', methods=['PUT'])
@api_login_required
def update_vehicle(vehicle_id):
    """Update existing vehicle"""
    data = request.form
    picture_path = save_upload('picture', 'vehicles')

    db = get_db()
    old = db.execute('SELECT picture FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    # A new upload replaces the picture; otherwise keep the existing one
    db.execute('''UPDATE vehicle SET manufacturer=?, model=?, year=?,
                 engine=?, vin=?, nickname=?, picture=COALESCE(?, picture) WHERE id=?''',
              (data['manufacturer'], data['model'], data['year'],
               data.get('engine', ''), data.get('vin', ''), data.get('nickname', ''),
               picture_path, vehicle_id))
    db.commit()
    db.close()
    if picture_path and old:
        remove_upload(old['picture'])
    return jsonify({'success': True})


@bp.route('/api/vehicle/<int:vehicle_id>', methods=['DELETE'])
@api_login_required
def delete_vehicle(vehicle_id):
    """Delete a vehicle, everything recorded against it, and its uploaded files"""
    db = get_db()
    vehicle = db.execute('SELECT picture FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    if not vehicle:
        db.close()
        return jsonify({'error': 'Vehicle not found'}), 404

    # Collect file paths before the rows go away
    files = [vehicle['picture']]
    for table, column in (('service_records', 'receipt_path'),
                          ('documents', 'file_path')):
        rows = db.execute(f'SELECT {column} FROM {table} WHERE vehicle_id = ? AND {column} IS NOT NULL',
                          (vehicle_id,)).fetchall()
        files.extend(r[column] for r in rows)
    its_services = '(SELECT id FROM service_records WHERE vehicle_id = ?)'
    files.extend(r['file_path'] for r in db.execute(
        f'SELECT file_path FROM service_attachments WHERE service_id IN {its_services}',
        (vehicle_id,)).fetchall())
    db.execute(f'DELETE FROM service_attachments WHERE service_id IN {its_services}', (vehicle_id,))
    db.execute(f'DELETE FROM service_items WHERE service_id IN {its_services}', (vehicle_id,))

    # Parts are a shared shelf, so they outlive the vehicle. What it used
    # stays used (deleting the installs would put it back in stock); the
    # installs just lose their link to the vehicle and its services.
    db.execute(f'UPDATE part_installs SET vehicle_id = NULL, service_id = NULL '
               f'WHERE vehicle_id = ? OR service_id IN {its_services}',
               (vehicle_id, vehicle_id))
    # Legacy pre-v3 tables kept as a migration backup still reference vehicle(id) and service_records(id)
    db.execute(f'DELETE FROM service_supplies WHERE service_id IN {its_services} '
               'OR supply_id IN (SELECT id FROM supplies WHERE vehicle_id = ?)',
               (vehicle_id, vehicle_id))
    db.execute(f'UPDATE supply_units SET installed_service_id = NULL WHERE installed_service_id IN {its_services}',
               (vehicle_id,))
    db.execute('DELETE FROM supply_units WHERE vehicle_id = ? '
               'OR supply_id IN (SELECT id FROM supplies WHERE vehicle_id = ?)',
               (vehicle_id, vehicle_id))
    db.execute('DELETE FROM supplies WHERE vehicle_id = ?', (vehicle_id,))
    for table in ('service_records', 'maintenance_schedules', 'fuel_records',
                  'service_reminders', 'documents', 'tire_install_log', 'vehicle_costs', 'vehicle_specs',
                  'tire_rotations', 'tread_readings', 'tires'):
        db.execute(f'DELETE FROM {table} WHERE vehicle_id = ?', (vehicle_id,))
    db.execute('UPDATE users SET default_vehicle_id = NULL WHERE default_vehicle_id = ?', (vehicle_id,))
    db.execute('DELETE FROM vehicle WHERE id = ?', (vehicle_id,))
    db.commit()
    db.close()

    for path in set(files):
        remove_upload(path)
    return jsonify({'success': True})


@bp.route('/api/vehicle/decode-vin/<vin>', methods=['GET'])
@api_login_required
def decode_vin(vin):
    """Decode VIN using NHTSA API"""
    try:
        # NHTSA VIN Decoder API
        url = f'https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{quote(vin, safe="")}'
        response = requests.get(url, params={'format': 'json'}, headers=NHTSA_HEADERS, timeout=10)

        if response.status_code == 200:
            data = response.json()

            # Extract relevant information from the response
            if data.get('Results') and len(data['Results']) > 0:
                result = data['Results'][0]

                # Return simplified vehicle information
                return jsonify({
                    'success': True,
                    'data': {
                        'vin': result.get('VIN', ''),
                        'manufacturer': result.get('Make', ''),
                        'model': result.get('Model', ''),
                        'year': result.get('ModelYear', ''),
                        'engine': result.get('EngineModel', '') or result.get('EngineCylinders', ''),
                        'body_type': result.get('BodyClass', ''),
                        'vehicle_type': result.get('VehicleType', ''),
                        'plant_city': result.get('PlantCity', ''),
                        'plant_state': result.get('PlantState', ''),
                        'plant_country': result.get('PlantCountry', ''),
                        'error_codes': result.get('ErrorCode', ''),
                        'error_text': result.get('ErrorText', '')
                    }
                })
            else:
                return jsonify({'success': False, 'error': 'No data returned from NHTSA'}), 400
        else:
            error_msg = f'NHTSA API returned status {response.status_code}'
            if response.text:
                error_msg += f': {response.text[:100]}'
            return jsonify({'success': False, 'error': error_msg}), 500

    except requests.exceptions.Timeout:
        return jsonify({'success': False, 'error': 'Request to NHTSA API timed out. Please try again.'}), 504
    except requests.exceptions.RequestException as e:
        return jsonify({'success': False, 'error': f'Network error: {str(e)}'}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': f'Error: {str(e)}'}), 500


@bp.route('/api/vehicle/recalls', methods=['GET'])
@api_login_required
def check_recalls():
    """Check for recalls using NHTSA API"""
    make = request.args.get('make')
    model = request.args.get('model')
    year = request.args.get('year')

    if not make or not model or not year:
        return jsonify({'success': False, 'error': 'Make, model, and year are required'}), 400

    return _fetch_recalls({'make': make, 'model': model, 'modelYear': year})


@bp.route('/api/vehicle/recalls-by-vin/<vin>', methods=['GET'])
@api_login_required
def check_recalls_by_vin(vin):
    """Check for recalls by VIN using NHTSA API"""
    return _fetch_recalls({'vin': vin})


@bp.route('/api/vehicle/recalls/create-reminders', methods=['POST'])
@api_login_required
def create_recall_reminders():
    """Create reminders for vehicle recalls"""
    try:
        data = request.json
        vehicle_id = data.get('vehicle_id')
        recalls = data.get('recalls', [])

        if not vehicle_id or not recalls:
            return jsonify({'success': False, 'error': 'Vehicle ID and recalls are required'}), 400

        db = get_db()
        created_count = 0

        for recall in recalls:
            campaign_number = recall.get('nhtsa_campaign_number', '')
            subject = recall.get('subject', '')
            component = recall.get('component', '')
            service_type = f"Recall Repair: {campaign_number}"

            # Check if reminder already exists for this recall. Exact match:
            # a LIKE '%<number>%' with a blank number matched every reminder.
            existing = db.execute(
                'SELECT id FROM service_reminders WHERE vehicle_id = ? AND service_type = ? AND completed = 0',
                (vehicle_id, service_type)
            ).fetchone()

            if not existing:
                # Create reminder for this recall
                notes = f"Component: {component}\n\nSubject: {subject}\n\n"
                notes += f"Summary: {recall.get('summary', 'N/A')}\n\n"
                notes += f"Remedy: {recall.get('remedy', 'N/A')}"

                db.execute(
                    'INSERT INTO service_reminders (vehicle_id, service_type, notes, completed) VALUES (?, ?, ?, ?)',
                    (vehicle_id, service_type, notes, 0)
                )
                created_count += 1

        db.commit()
        db.close()

        return jsonify({
            'success': True,
            'created': created_count,
            'message': f'Created {created_count} recall reminder(s)'
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/vehicles/overview', methods=['GET'])
@api_login_required
def get_vehicles_overview():
    """Every vehicle in your order, with the facts the Vehicles page shows"""
    today = datetime.now().date()
    db = get_db()
    default_id = user_default_vehicle(db, _api_user().id)
    cards = [vehicle_card(db, v, today, default_id)
             for v in db.execute(f'SELECT * FROM vehicle {VEHICLE_ORDER}').fetchall()]
    db.commit()
    db.close()
    return jsonify(cards)


@bp.route('/api/vehicle/<int:vehicle_id>/details', methods=['GET'])
@api_login_required
def get_vehicle_details(vehicle_id):
    """Everything about one vehicle for its detail page"""
    today = datetime.now().date()
    db = get_db()
    try:
        vehicle = _require_vehicle(db, vehicle_id)
        card = vehicle_card(db, vehicle, today, user_default_vehicle(db, _api_user().id))
        s = ownership_summary(db, vehicle_id, today)
        card.update({
            'created_at': vehicle['created_at'],
            'specs': spec_values(db, vehicle_id),
            'attention': [] if is_sold(vehicle) else vehicle_attention(db, vehicle, today),
            'ownership': {k: s[k] for k in ('total', 'per_year', 'per_month', 'cost_per_mile', 'running',
                                             'purchase', 'purchase_counted_as', 'since', 'years', 'miles')},
        })
        card['recent_services'] = [
            {'id': r['id'], 'date': r['date'], 'odometer': r['odometer'], 'provider': r['service_provider'],
             'title': r['service_types'] or r['repairs_completed'] or r['service_provider'],
             'amount': dollars(int(r['cost_cents'] or 0) + round((r['supplies_cost'] or 0) * 100))}
            for r in db.execute(f'{SERVICE_SELECT} WHERE s.vehicle_id = ? ORDER BY s.date DESC, s.id DESC LIMIT 5',
                                (vehicle_id,)).fetchall()]
        card['recent_fuel'] = [
            {'date': f['date'], 'odometer': f['odometer'], 'gallons': f['gallons'], 'mpg': f['mpg'],
             'station': f['station'], 'amount': dollars(f['cost_cents'])}
            for f in db.execute('''SELECT * FROM fuel_records WHERE vehicle_id = ?
                                   ORDER BY date DESC, odometer DESC LIMIT 5''', (vehicle_id,)).fetchall()]
        tire = db.execute('SELECT * FROM tires WHERE vehicle_id = ? AND is_installed = 1', (vehicle_id,)).fetchone()
        card['tires'] = _tire_dict(db, tire, card['current_odometer']) if tire else None
        card['warranties'] = [i for i in load_installs(db, 'pi.vehicle_id = ? AND pi.removed_date IS NULL',
                                                       (vehicle_id,)) if i['warranty']]
        db.commit()
        return jsonify(card)
    finally:
        db.close()


@bp.route('/api/vehicles/order', methods=['PUT'])
@api_login_required
def set_vehicle_order():
    """`ids`: vehicle ids in the order to show them"""
    ids = _payload().get('ids')
    if not isinstance(ids, list) or not ids:
        raise ApiError('ids must be a list of vehicle ids')
    try:
        ids = [int(i) for i in ids]
    except (TypeError, ValueError):
        raise ApiError('ids must be a list of vehicle ids')
    with db_session() as db:
        for position, vehicle_id in enumerate(ids):
            db.execute('UPDATE vehicle SET sort_order = ? WHERE id = ?', (position, vehicle_id))
    return jsonify({'success': True})


@bp.route('/api/vehicle/<int:vehicle_id>/status', methods=['PUT'])
@api_login_required
def set_vehicle_status(vehicle_id):
    """Mark a vehicle sold ({status: 'sold', sold_date, sale_price}) or
    back in use ({status: 'active'})"""
    data = _payload()
    status = _text(data, 'status')
    with db_session() as db:
        _require_vehicle(db, vehicle_id)
        if status == 'sold':
            sold_date = _date(data, 'sold_date', 'Date sold')
            if not sold_date:
                raise ApiError('Date sold is required')
            db.execute("UPDATE vehicle SET status = 'sold', sold_date = ?, sale_price_cents = ? WHERE id = ?",
                       (sold_date, to_cents(_number(data, 'sale_price', 'Sale price')), vehicle_id))
            # It can't be anyone's default any more
            db.execute('UPDATE users SET default_vehicle_id = NULL WHERE default_vehicle_id = ?', (vehicle_id,))
        elif status == 'active':
            db.execute("UPDATE vehicle SET status = 'active', sold_date = NULL, sale_price_cents = NULL WHERE id = ?",
                       (vehicle_id,))
        else:
            raise ApiError("Status must be 'active' or 'sold'")
    return jsonify({'success': True})


@bp.route('/api/profile/default-vehicle', methods=['PUT'])
@api_login_required
def set_default_vehicle():
    """The vehicle selected when you sign in; blank for none"""
    vehicle_id = _number(_payload(), 'vehicle_id', 'Vehicle', integer=True)
    with db_session() as db:
        if vehicle_id:
            if is_sold(_require_vehicle(db, vehicle_id)):
                raise ApiError('A sold vehicle cannot be the default')
        db.execute('UPDATE users SET default_vehicle_id = ? WHERE id = ?', (vehicle_id, _api_user().id))
    return jsonify({'success': True})


@bp.route('/api/vehicle/<int:vehicle_id>/specs', methods=['PUT'])
@api_login_required
def set_vehicle_specs(vehicle_id):
    """`values`: {field_id: text}. A blank value removes it."""
    values = _payload().get('values')
    if not isinstance(values, dict):
        raise ApiError('values must be an object of field id to text')
    with db_session() as db:
        _require_vehicle(db, vehicle_id)
        for field_id, value in values.items():
            try:
                field_id = int(field_id)
            except (TypeError, ValueError):
                raise ApiError('Unknown spec field')
            if not db.execute('SELECT 1 FROM spec_fields WHERE id = ?', (field_id,)).fetchone():
                raise ApiError('Unknown spec field; reload and try again')
            text = str(value).strip() if value is not None else ''
            if text:
                db.execute('''INSERT INTO vehicle_specs (vehicle_id, field_id, value) VALUES (?, ?, ?)
                              ON CONFLICT(vehicle_id, field_id) DO UPDATE SET value = excluded.value''',
                           (vehicle_id, field_id, text[:200]))
            else:
                db.execute('DELETE FROM vehicle_specs WHERE vehicle_id = ? AND field_id = ?', (vehicle_id, field_id))
    return jsonify({'success': True})


@bp.route('/api/spec-fields', methods=['GET'])
@api_login_required
def get_spec_fields():
    db = get_db()
    rows = db.execute('''SELECT f.id, f.name, (SELECT COUNT(*) FROM vehicle_specs s WHERE s.field_id = f.id) AS uses
                         FROM spec_fields f ORDER BY COALESCE(f.position, 1000000), f.id''').fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@bp.route('/api/spec-fields', methods=['POST'])
@api_admin_required
def add_spec_field():
    data = _payload()
    with db_session() as db:
        name = _spec_field_name(db, data)
        position = db.execute('SELECT COALESCE(MAX(position), -1) + 1 AS p FROM spec_fields').fetchone()['p']
        field_id = db.execute('INSERT INTO spec_fields (name, position) VALUES (?, ?)', (name, position)).lastrowid
    return jsonify({'success': True, 'id': field_id})


@bp.route('/api/spec-fields/<int:field_id>', methods=['PUT'])
@api_admin_required
def rename_spec_field(field_id):
    data = _payload()
    with db_session() as db:
        name = _spec_field_name(db, data, field_id)
        if db.execute('UPDATE spec_fields SET name = ? WHERE id = ?', (name, field_id)).rowcount == 0:
            raise ApiError('Field not found', 404)
    return jsonify({'success': True})


@bp.route('/api/spec-fields/<int:field_id>', methods=['DELETE'])
@api_admin_required
def delete_spec_field(field_id):
    """Delete a field and every vehicle's value for it"""
    with db_session() as db:
        if not db.execute('SELECT 1 FROM spec_fields WHERE id = ?', (field_id,)).fetchone():
            raise ApiError('Field not found', 404)
        db.execute('DELETE FROM vehicle_specs WHERE field_id = ?', (field_id,))
        db.execute('DELETE FROM spec_fields WHERE id = ?', (field_id,))
    return jsonify({'success': True})


@bp.route('/api/spec-fields/order', methods=['PUT'])
@api_admin_required
def set_spec_field_order():
    ids = _payload().get('ids')
    if not isinstance(ids, list):
        raise ApiError('ids must be a list of field ids')
    with db_session() as db:
        for position, field_id in enumerate(ids):
            db.execute('UPDATE spec_fields SET position = ? WHERE id = ?', (position, int(field_id)))
    return jsonify({'success': True})


@bp.route('/api/vehicle/<int:vehicle_id>/check-recalls', methods=['POST'])
@api_login_required
def check_vehicle_recalls(vehicle_id):
    """Ask NHTSA for recalls on this vehicle (by VIN when it has a full one,
    otherwise by make, model and year) and remember what came back"""
    db = get_db()
    vehicle = _require_vehicle(db, vehicle_id)
    db.close()
    vin = (vehicle['vin'] or '').strip()
    params = {'vin': vin} if len(vin) == 17 else \
        {'make': vehicle['manufacturer'], 'model': vehicle['model'], 'modelYear': vehicle['year']}
    recalls = fetch_recalls_list(params)
    campaigns = sorted({r['nhtsa_campaign_number'] for r in recalls if r['nhtsa_campaign_number']})
    with db_session() as db:
        db.execute('UPDATE vehicle SET recalls_checked_at = ?, recall_campaigns = ? WHERE id = ?',
                   (datetime.now(timezone.utc).isoformat(timespec='seconds'), json.dumps(campaigns), vehicle_id))
        status = recall_status(db, db.execute('SELECT * FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone())
    return jsonify({'success': True, 'count': len(recalls), 'recalls': recalls, 'status': status,
                    'searched_by': 'vin' if 'vin' in params else 'model'})
