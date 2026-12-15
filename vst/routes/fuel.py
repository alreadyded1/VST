"""Fuel tracker, insights, CSV import/export, and driving pace routes."""

import csv
import io
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, make_response, request

from vst.auth import api_login_required
from vst.db import db_session, get_db
from vst.extensions import ApiError, _date, _flag, _number, _parse_date, _payload, _text
from vst.fuel_math import (
    FUEL_GRADES,
    FUEL_PERIODS,
    annotate_fuel_records,
    driving_pace,
    latest_odometer,
    recalculate_mpg,
    weighted_avg_mpg,
)
from vst.money import dollars, to_cents
from vst.routes.services import odometer_warning

bp = Blueprint('fuel', __name__)


def _fuel_dict(row, notes=None):
    record = dict(row)
    record['full_tank'] = record.get('full_tank') is None or bool(record['full_tank'])
    record['missed_fillup'] = bool(record.get('missed_fillup'))
    record['cost'] = dollars(record.get('cost_cents'))
    record.update((notes or {}).get(record['id'], {}))
    return record


def _fuel_fields(data):
    """Validated fields of a fuel record. Any two of gallons, cost and
    price_per_gallon are enough; the third is worked out."""
    fuel_date = _date(data, 'date', 'Date')
    if not fuel_date:
        raise ApiError('Date is required')
    odometer = _number(data, 'odometer', 'Odometer', integer=True)
    if odometer is None:
        raise ApiError('Odometer is required')
    gallons = _number(data, 'gallons', 'Gallons')
    cost = _number(data, 'cost', 'Total cost')
    price = _number(data, 'price_per_gallon', 'Price per gallon')
    if gallons is None and cost is not None and price:
        gallons = round(cost / price, 3)
    if cost is None and gallons is not None and price is not None:
        cost = gallons * price
    if not gallons:
        raise ApiError('Gallons is required (or give the total cost and price per gallon)')
    if cost is None:
        raise ApiError('Total cost is required (or give the gallons and price per gallon)')
    # The form requires a station; the API stays lenient for imports and
    # older clients that never sent one
    station = _text(data, 'station') or ''
    full_tank = data.get('full_tank')
    return {
        'date': fuel_date,
        'odometer': odometer,
        'gallons': gallons,
        'cost_cents': to_cents(cost),
        'station': station,
        # Older clients don't send full_tank: every fill-up was a full tank
        'full_tank': 1 if full_tank is None or full_tank is True or _flag(data, 'full_tank') else 0,
        'missed_fillup': 1 if data.get('missed_fillup') is True or _flag(data, 'missed_fillup') else 0,
        'grade': _text(data, 'grade'),
        'notes': _text(data, 'notes'),
    }


def _fuel_save_result(db, vehicle_id, fuel_id, fields):
    """What a fill-up save reports back: its MPG and anything worth a look"""
    record = db.execute('SELECT mpg FROM fuel_records WHERE id = ?', (fuel_id,)).fetchone()
    note = annotate_fuel_records(db, vehicle_id).get(fuel_id, {})
    alert = None
    if note.get('low_economy'):
        drop = round((1 - record['mpg'] / note['recent_avg_mpg']) * 100)
        alert = (f"This tank came in at {record['mpg']:g} MPG, {drop}% below your recent "
                 f"{note['recent_avg_mpg']:g}. One low tank can be weather or short trips; if it "
                 'keeps up, check tire pressure and whether a service is due.')
    return {
        'success': True, 'id': fuel_id, 'mpg': record['mpg'],
        'warning': odometer_warning(db, vehicle_id, fields['date'], fields['odometer'], fuel_id=fuel_id),
        'economy_alert': alert,
    }


@bp.route('/api/fuel', methods=['GET'])
@api_login_required
def get_fuel_records():
    """Get all fuel records for a vehicle with optional pagination"""
    vehicle_id = request.args.get('vehicle_id')
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', 20, type=int)

    db = get_db()

    # Base query and count query
    if vehicle_id:
        base_query = 'SELECT * FROM fuel_records WHERE vehicle_id = ? ORDER BY date DESC, odometer DESC'
        count_query = 'SELECT COUNT(*) as total FROM fuel_records WHERE vehicle_id = ?'
        params = (vehicle_id,)
        notes = annotate_fuel_records(db, vehicle_id)
    else:
        base_query = 'SELECT * FROM fuel_records ORDER BY date DESC, odometer DESC'
        count_query = 'SELECT COUNT(*) as total FROM fuel_records'
        params = ()
        notes = {}

    # If pagination requested, add LIMIT and OFFSET
    if page is not None:
        total_count = db.execute(count_query, params).fetchone()['total']
        offset = (page - 1) * per_page
        query = base_query + ' LIMIT ? OFFSET ?'
        records = db.execute(query, params + (per_page, offset)).fetchall()

        db.close()
        return jsonify({
            'data': [_fuel_dict(row, notes) for row in records],
            'total': total_count,
            'page': page,
            'per_page': per_page,
            'total_pages': (total_count + per_page - 1) // per_page
        })

    # Return all results (backwards compatibility)
    records = db.execute(base_query, params).fetchall()
    db.close()
    return jsonify([_fuel_dict(row, notes) for row in records])


@bp.route('/api/fuel', methods=['POST'])
@api_login_required
def add_fuel_record():
    """Add new fuel record and calculate MPG.

    JSON: vehicle_id, date, odometer, station, and any two of gallons, cost
    and price_per_gallon. Optional: full_tank (default true), missed_fillup,
    grade, notes."""
    data = _payload()
    vehicle_id = _number(data, 'vehicle_id', 'Vehicle', integer=True)
    if not vehicle_id:
        raise ApiError('Vehicle ID is required')
    fields = _fuel_fields(data)

    with db_session() as db:
        cursor = db.execute('''INSERT INTO fuel_records
                              (vehicle_id, date, gallons, cost_cents, odometer, station, missed_fillup,
                               full_tank, grade, notes)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                           (vehicle_id, fields['date'], fields['gallons'], fields['cost_cents'],
                            fields['odometer'], fields['station'], fields['missed_fillup'],
                            fields['full_tank'], fields['grade'], fields['notes']))
        recalculate_mpg(db, vehicle_id)
        result = _fuel_save_result(db, vehicle_id, cursor.lastrowid, fields)
    return jsonify(result)


@bp.route('/api/fuel/<int:fuel_id>', methods=['GET'])
@api_login_required
def get_fuel_record(fuel_id):
    """Get a specific fuel record"""
    db = get_db()
    record = db.execute('SELECT * FROM fuel_records WHERE id = ?', (fuel_id,)).fetchone()
    db.close()

    if record:
        return jsonify(_fuel_dict(record))
    return jsonify({'error': 'Fuel record not found'}), 404


@bp.route('/api/fuel/<int:fuel_id>', methods=['PUT'])
@api_login_required
def update_fuel_record(fuel_id):
    """Update an existing fuel record"""
    fields = _fuel_fields(_payload())
    with db_session() as db:
        record = db.execute('SELECT vehicle_id FROM fuel_records WHERE id = ?', (fuel_id,)).fetchone()
        if not record:
            raise ApiError('Fuel record not found', 404)
        db.execute('''UPDATE fuel_records
                     SET date=?, gallons=?, cost_cents=?, odometer=?, station=?, missed_fillup=?,
                         full_tank=?, grade=?, notes=?
                     WHERE id=?''',
                  (fields['date'], fields['gallons'], fields['cost_cents'], fields['odometer'],
                   fields['station'], fields['missed_fillup'], fields['full_tank'],
                   fields['grade'], fields['notes'], fuel_id))
        # Recalculate the whole chain: this edit may have shifted the neighbours' MPG too
        recalculate_mpg(db, record['vehicle_id'])
        result = _fuel_save_result(db, record['vehicle_id'], fuel_id, fields)
    return jsonify(result)


@bp.route('/api/fuel/<int:fuel_id>', methods=['DELETE'])
@api_login_required
def delete_fuel_record(fuel_id):
    """Delete a fuel record and fix up the MPG of the record after it"""
    db = get_db()
    record = db.execute('SELECT vehicle_id FROM fuel_records WHERE id = ?', (fuel_id,)).fetchone()
    db.execute('DELETE FROM fuel_records WHERE id = ?', (fuel_id,))
    if record:
        recalculate_mpg(db, record['vehicle_id'])
    db.commit()
    db.close()
    return jsonify({'success': True})


@bp.route('/api/fuel/insights', methods=['GET'])
@api_login_required
def get_fuel_insights():
    """Fuel totals for a vehicle over a period: `period` is 30d, ytd, 12m or
    all (default). Cost per mile only counts fill-ups whose miles are fully
    accounted for, so a missed fill-up doesn't make driving look cheaper."""
    vehicle_id = request.args.get('vehicle_id', type=int)
    if not vehicle_id:
        raise ApiError('vehicle_id is required')
    period = request.args.get('period', 'all')
    if period not in FUEL_PERIODS:
        raise ApiError('period must be one of ' + ', '.join(FUEL_PERIODS))
    today = datetime.now().date()
    start = {'30d': today - timedelta(days=30), '12m': today - timedelta(days=365),
             'ytd': today.replace(month=1, day=1), 'all': None}[period]
    start_date = start.isoformat() if start else None

    db = get_db()
    notes = annotate_fuel_records(db, vehicle_id)
    rows = db.execute('SELECT * FROM fuel_records WHERE vehicle_id = ? ORDER BY date, odometer, id',
                      (vehicle_id,)).fetchall()
    pace = driving_pace(db, vehicle_id)
    db.close()

    records = [_fuel_dict(r, notes) for r in rows if not start_date or r['date'] >= start_date]
    gallons = sum(r['gallons'] or 0 for r in records)
    spent = sum(r['cost_cents'] or 0 for r in records)
    miles = sum(r['distance'] or 0 for r in records)
    tanks = [r for r in records if r['mpg']]
    trip_miles = sum(r['trip_miles'] for r in tanks)
    trip_gallons = sum(r['trip_gallons'] for r in tanks)
    accounted = [r for r in records if r['distance'] and not r['missed_fillup']]
    accounted_miles = sum(r['distance'] for r in accounted)

    months = {}
    for r in records:
        month = months.setdefault(r['date'][:7], {'month': r['date'][:7], 'cents': 0, 'gallons': 0, 'miles': 0})
        month['cents'] += r['cost_cents'] or 0
        month['gallons'] = round(month['gallons'] + (r['gallons'] or 0), 3)
        month['miles'] += r['distance'] or 0

    return jsonify({
        'period': period,
        'start_date': start_date,
        'fill_ups': len(records),
        'gallons': round(gallons, 3),
        'spent': dollars(spent),
        'miles': miles,
        'avg_mpg': round(trip_miles / trip_gallons, 2) if trip_gallons else None,
        'best_mpg': max((r['mpg'] for r in tanks), default=None),
        'avg_price_per_gallon': round(spent / 100 / gallons, 3) if gallons else None,
        'cost_per_mile': round(sum(r['cost_cents'] or 0 for r in accounted) / 100 / accounted_miles, 3)
                         if accounted_miles else None,
        'low_economy_tanks': sum(1 for r in tanks if r['low_economy']),
        'monthly': [{'month': m, 'spent': dollars(months[m]['cents']), 'gallons': months[m]['gallons'],
                     'miles': months[m]['miles']} for m in sorted(months)],
        'pace': pace,
    })


FUEL_CSV_COLUMNS = ['date', 'odometer', 'gallons', 'cost', 'station', 'full_tank', 'missed_fillup',
                    'grade', 'notes']


def _csv_flag(value, default):
    value = (value or '').strip().lower()
    if not value:
        return default
    return value in ('yes', 'y', 'true', '1')


@bp.route('/api/fuel/export-csv', methods=['GET'])
@api_login_required
def export_fuel_csv():
    """Export fuel records to CSV. The file can be imported back in; `mpg`
    is informational and recalculated on import."""
    vehicle_id = request.args.get('vehicle_id')
    query = 'SELECT * FROM fuel_records'
    params = ()
    if vehicle_id:
        query += ' WHERE vehicle_id = ?'
        params = (vehicle_id,)
    db = get_db()
    records = [_fuel_dict(r) for r in db.execute(query + ' ORDER BY date DESC, odometer DESC', params).fetchall()]
    db.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(FUEL_CSV_COLUMNS + ['mpg'])
    for record in records:
        writer.writerow([
            record['date'] or '',
            record['odometer'],
            record['gallons'],
            record['cost'],
            record['station'] or '',
            'yes' if record['full_tank'] else 'no',
            'yes' if record['missed_fillup'] else '',
            record['grade'] or '',
            record['notes'] or '',
            record['mpg'] or ''
        ])

    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=fuel_records.csv'
    return response


@bp.route('/api/fuel/template-csv', methods=['GET'])
@api_login_required
def download_fuel_template():
    """Download a CSV template for importing fuel records"""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(FUEL_CSV_COLUMNS)
    # full_tank: yes (default when blank) or no. missed_fillup: yes or blank.
    writer.writerow(['2024-01-15', '50000', '12.5', '45.00', 'Shell', 'yes', '', 'Regular', ''])
    writer.writerow(['2024-01-22', '50350', '4.0', '14.80', 'BP', 'no', '', 'Regular', 'Topped up before a trip'])

    output.seek(0)
    response = make_response(output.getvalue())
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = 'attachment; filename=fuel_records_template.csv'
    return response


@bp.route('/api/fuel/import-csv', methods=['POST'])
@api_login_required
def import_fuel_csv():
    """Import fuel records from CSV. Rows that match a record already there
    (same date, odometer and gallons) are skipped, so importing the same
    file twice doesn't duplicate anything."""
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

        for row_num, row in enumerate(csv_reader, start=2):  # Start at 2 because of header
            try:
                row = {(k or '').strip(): (v or '').strip() for k, v in row.items()}
                if not row.get('date') or not row.get('odometer') or not row.get('gallons') or not row.get('cost'):
                    errors.append(f"Row {row_num}: Missing required fields")
                    continue
                if _parse_date(row['date']) is None:
                    errors.append(f"Row {row_num}: Invalid date format (use YYYY-MM-DD)")
                    continue
                try:
                    odometer = int(float(row['odometer']))
                    gallons = float(row['gallons'])
                    cost_cents = to_cents(float(row['cost']))
                except ValueError:
                    errors.append(f"Row {row_num}: Invalid numeric value")
                    continue

                duplicate = db.execute('''SELECT 1 FROM fuel_records
                                          WHERE vehicle_id = ? AND date = ? AND odometer = ?
                                            AND ABS(gallons - ?) < 0.0005''',
                                       (vehicle_id, row['date'], odometer, gallons)).fetchone()
                if duplicate:
                    skipped_count += 1
                    continue

                # MPG is computed for the whole chain below
                db.execute('''
                    INSERT INTO fuel_records
                    (vehicle_id, date, odometer, gallons, cost_cents, station, full_tank, missed_fillup, grade, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (vehicle_id, row['date'], odometer, gallons, cost_cents, row.get('station', ''),
                      1 if _csv_flag(row.get('full_tank'), True) else 0,
                      1 if _csv_flag(row.get('missed_fillup'), False) else 0,
                      row.get('grade') or None, row.get('notes') or None))
                imported_count += 1

            except Exception as e:
                errors.append(f"Row {row_num}: {str(e)}")

        if imported_count:
            recalculate_mpg(db, vehicle_id)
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


@bp.route('/api/vehicle/<int:vehicle_id>/driving-pace', methods=['GET'])
@api_login_required
def get_driving_pace(vehicle_id):
    db = get_db()
    pace = driving_pace(db, vehicle_id)
    pace['current_odometer'] = latest_odometer(db, vehicle_id)
    db.close()
    return jsonify(pace)


@bp.route('/api/vehicle/<int:vehicle_id>/driving-pace', methods=['PUT'])
@api_login_required
def set_driving_pace(vehicle_id):
    """Set how many miles a year this vehicle is driven, used to project
    when mileage-based reminders will come due. Blank goes back to the
    estimate from the vehicle's records."""
    miles = _number(_payload(), 'miles_per_year', 'Miles per year', integer=True) or None
    with db_session() as db:
        cursor = db.execute('UPDATE vehicle SET miles_per_year = ? WHERE id = ?', (miles, vehicle_id))
        if cursor.rowcount == 0:
            raise ApiError('Vehicle not found', 404)
        pace = driving_pace(db, vehicle_id)
    return jsonify({'success': True, **pace})
