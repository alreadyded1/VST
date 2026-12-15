"""Cost-of-ownership and vehicle fixed-cost routes."""

from datetime import datetime

from flask import Blueprint, jsonify

from vst.auth import api_login_required
from vst.db import VEHICLE_ORDER, db_session, get_db, is_sold
from vst.extensions import ApiError, _date, _number, _parse_date, _payload, _text
from vst.money import dollars, to_cents
from vst.ownership import (
    COST_CATEGORIES,
    COST_REPEATS,
    _require_vehicle,
    cost_dates,
    next_cost_date,
    ownership_summary,
)
from vst.routes.dashboard import _vehicle_name

bp = Blueprint('costs', __name__)


def _cost_dict(row, today=None):
    cost = dict(row)
    dates = cost_dates(row, end=today)
    cost['amount'] = dollars(cost['amount_cents'])
    cost['times_so_far'] = len(dates)
    cost['total_so_far'] = dollars(len(dates) * cost['amount_cents'])
    cost['next_date'] = next_cost_date(row, today)
    return cost


def _cost_fields(data):
    category = _text(data, 'category')
    if category not in COST_CATEGORIES:
        raise ApiError('Choose a category: ' + ', '.join(COST_CATEGORIES))
    amount = _number(data, 'amount', 'Amount')
    if amount is None:
        raise ApiError('Amount is required')
    start = _date(data, 'start_date', 'Date')
    if not start:
        raise ApiError('Date is required')
    repeat = _text(data, 'repeat') or 'none'
    if repeat not in COST_REPEATS:
        raise ApiError('Repeat must be one of ' + ', '.join(COST_REPEATS))
    end = _date(data, 'end_date', 'End date') if repeat != 'none' else None
    if end and end < start:
        raise ApiError('The end date is before the start date')
    return {'category': category, 'description': _text(data, 'description'), 'amount_cents': to_cents(amount),
            'start_date': start, 'repeat': repeat, 'end_date': end, 'notes': _text(data, 'notes')}


@bp.route('/api/vehicle/<int:vehicle_id>/ownership', methods=['GET'])
@api_login_required
def get_ownership(vehicle_id):
    """A vehicle's cost of ownership, plus the costs entered for it"""
    db = get_db()
    try:
        _require_vehicle(db, vehicle_id)
        summary = ownership_summary(db, vehicle_id)
        costs = db.execute('''SELECT * FROM vehicle_costs WHERE vehicle_id = ?
                              ORDER BY start_date DESC, id DESC''', (vehicle_id,)).fetchall()
        summary['costs'] = [_cost_dict(c) for c in costs]
        summary['categories'] = COST_CATEGORIES
        return jsonify(summary)
    finally:
        db.close()


@bp.route('/api/ownership/compare', methods=['GET'])
@api_login_required
def compare_ownership():
    """Cost of ownership side by side for every vehicle"""
    db = get_db()
    rows = []
    for vehicle in db.execute(f'SELECT * FROM vehicle {VEHICLE_ORDER}').fetchall():
        s = ownership_summary(db, vehicle['id'])
        rows.append({'id': vehicle['id'], 'name': _vehicle_name(vehicle), 'total': s['total'],
                     'per_year': s['per_year'], 'per_month': s['per_month'], 'miles': s['miles'],
                     'cost_per_mile': s['cost_per_mile'], 'running_cost_per_mile': s['running_cost_per_mile'],
                     'years': s['years'],
                     'full_price': bool(s['purchase']) and s['purchase_counted_as'] == 'price',
                     'sold': is_sold(vehicle)})
    db.close()
    return jsonify(rows)


@bp.route('/api/vehicle/<int:vehicle_id>/costs', methods=['POST'])
@api_login_required
def add_vehicle_cost(vehicle_id):
    f = _cost_fields(_payload())
    with db_session() as db:
        _require_vehicle(db, vehicle_id)
        cursor = db.execute('''INSERT INTO vehicle_costs
                               (vehicle_id, category, description, amount_cents, start_date, repeat, end_date, notes)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                            (vehicle_id, f['category'], f['description'], f['amount_cents'], f['start_date'],
                             f['repeat'], f['end_date'], f['notes']))
        cost_id = cursor.lastrowid
    return jsonify({'success': True, 'id': cost_id})


@bp.route('/api/vehicle-costs/<int:cost_id>', methods=['PUT'])
@api_login_required
def update_vehicle_cost(cost_id):
    f = _cost_fields(_payload())
    with db_session() as db:
        cursor = db.execute('''UPDATE vehicle_costs SET category=?, description=?, amount_cents=?, start_date=?,
                                      repeat=?, end_date=?, notes=? WHERE id=?''',
                            (f['category'], f['description'], f['amount_cents'], f['start_date'],
                             f['repeat'], f['end_date'], f['notes'], cost_id))
        if cursor.rowcount == 0:
            raise ApiError('Cost not found', 404)
    return jsonify({'success': True})


@bp.route('/api/vehicle-costs/<int:cost_id>', methods=['DELETE'])
@api_login_required
def delete_vehicle_cost(cost_id):
    with db_session() as db:
        if db.execute('DELETE FROM vehicle_costs WHERE id = ?', (cost_id,)).rowcount == 0:
            raise ApiError('Cost not found', 404)
    return jsonify({'success': True})


@bp.route('/api/vehicle/<int:vehicle_id>/ownership-settings', methods=['PUT'])
@api_login_required
def set_ownership_settings(vehicle_id):
    """`purchase_odometer` (miles when bought) and `current_value` (what the
    vehicle is worth now). Blank clears either."""
    data = _payload()
    with db_session() as db:
        _require_vehicle(db, vehicle_id)
        db.execute('UPDATE vehicle SET purchase_odometer = ?, current_value_cents = ? WHERE id = ?',
                   (_number(data, 'purchase_odometer', 'Odometer at purchase', integer=True),
                    to_cents(_number(data, 'current_value', 'Current value')), vehicle_id))
    return jsonify({'success': True})
