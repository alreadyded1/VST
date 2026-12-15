"""Vehicle cost-of-ownership calculations (fixed, recurring, depreciation, and running costs)."""

from datetime import datetime

from vst.db import PARTS_CENTS_SQL, is_sold
from vst.extensions import ApiError, _parse_date, add_months
from vst.fuel_math import latest_odometer
from vst.money import dollars


COST_CATEGORIES = ['Purchase', 'Insurance', 'Registration', 'Tax', 'Loan payment', 'Parking & tolls', 'Other']

COST_REPEATS = {'none': 0, 'monthly': 1, 'quarterly': 3, 'semiannual': 6, 'annual': 12}

RUNNING_KINDS = ['fuel', 'service', 'tires']


def cost_dates(cost, start=None, end=None):
    """The dates a cost falls on between `start` and `end` (inclusive,
    dates). Each one is counted from the original start date, so a payment
    on the 31st lands on the last day of shorter months and comes back."""
    first = _parse_date(cost['start_date'])
    if not first:
        return []
    end = end or datetime.now().date()
    last = _parse_date(cost['end_date']) if cost['end_date'] else None
    if last and last < end:
        end = last
    step = COST_REPEATS.get(cost['repeat'] or 'none', 0)
    dates = []
    n = 0
    while True:
        when = add_months(first, n * step) if step else first
        if when > end:
            break
        if not start or when >= start:
            dates.append(when)
        if not step:
            break
        n += 1
    return dates


def next_cost_date(cost, today=None):
    today = today or datetime.now().date()
    step = COST_REPEATS.get(cost['repeat'] or 'none', 0)
    first = _parse_date(cost['start_date'])
    if not first:
        return None
    if not step:
        return first.isoformat() if first > today else None
    last = _parse_date(cost['end_date']) if cost['end_date'] else None
    n = 0
    while True:
        when = add_months(first, n * step)
        if last and when > last:
            return None
        if when > today:
            return when.isoformat()
        n += 1


def fixed_costs_cents(db, vehicle_id, start=None, end=None, include_purchase=True):
    """Entered costs falling between two dates, in cents, by category"""
    totals = {}
    for cost in db.execute('SELECT * FROM vehicle_costs WHERE vehicle_id = ?', (vehicle_id,)).fetchall():
        if cost['category'] == 'Purchase' and not include_purchase:
            continue
        count = len(cost_dates(cost, start, end))
        if count:
            totals[cost['category']] = totals.get(cost['category'], 0) + count * cost['amount_cents']
    return totals


def running_costs_cents(db, vehicle_id, start=None, end=None):
    """Fuel, service (with the parts used) and tires between two dates, in
    cents. Dates are ISO strings or None for open-ended."""
    clauses, params = ['vehicle_id = :v'], {'v': vehicle_id, 's': start, 'e': end}
    if start:
        clauses.append('{d} >= :s')
    if end:
        clauses.append('{d} <= :e')
    where = ' AND '.join(clauses)
    fuel = db.execute(f"SELECT COALESCE(SUM(cost_cents), 0) AS c FROM fuel_records WHERE {where.format(d='date')}",
                      params).fetchone()['c']
    service = db.execute(f'''SELECT COALESCE(SUM(s.cost_cents + {PARTS_CENTS_SQL}), 0) AS c FROM service_records s
                             WHERE {where.replace('vehicle_id', 's.vehicle_id').format(d='s.date')}''',
                         params).fetchone()['c']
    tires = db.execute(f'''SELECT COALESCE(SUM(purchase_price_cents), 0) AS c FROM tires
                           WHERE purchase_date IS NOT NULL AND {where.format(d='purchase_date')}''',
                       params).fetchone()['c']
    return {'fuel': int(fuel), 'service': int(service), 'tires': int(tires)}


def first_record_date(db, vehicle_id):
    """The earliest date anything was recorded for a vehicle"""
    row = db.execute('''SELECT MIN(d) AS d FROM (
                            SELECT MIN(start_date) AS d FROM vehicle_costs WHERE vehicle_id = :v
                            UNION ALL SELECT MIN(date) FROM fuel_records WHERE vehicle_id = :v
                            UNION ALL SELECT MIN(date) FROM service_records WHERE vehicle_id = :v
                            UNION ALL SELECT MIN(purchase_date) FROM tires WHERE vehicle_id = :v)''',
                     {'v': vehicle_id}).fetchone()
    return _parse_date(row['d']) if row and row['d'] else None


def earliest_odometer(db, vehicle_id):
    row = db.execute('''SELECT MIN(o) AS o FROM (
                            SELECT MIN(odometer) AS o FROM service_records WHERE vehicle_id = :v
                            UNION ALL SELECT MIN(odometer) FROM fuel_records WHERE vehicle_id = :v)''',
                     {'v': vehicle_id}).fetchone()
    return row['o'] if row else None


def ownership_summary(db, vehicle_id, today=None):
    """What a vehicle has cost to own, from the first record to today.

    The total counts the purchase as what the vehicle has lost in value
    (purchase price minus its current value) when a current value has been
    entered, otherwise as the full price. Cost per mile divides by the miles
    driven since the purchase odometer, or since the first reading on
    record. All amounts in dollars."""
    today = today or datetime.now().date()
    vehicle = db.execute('SELECT * FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    # A sold vehicle's costs stop at the sale, and its sale price is its
    # final value
    sold = is_sold(vehicle) and _parse_date(vehicle['sold_date'])
    if sold and sold < today:
        today = sold
    running = running_costs_cents(db, vehicle_id, end=today.isoformat())
    fixed = fixed_costs_cents(db, vehicle_id, end=today)
    purchase = fixed.pop('Purchase', 0)
    running_total = sum(running.values()) + sum(fixed.values())

    current_value = vehicle['current_value_cents']
    if sold and vehicle['sale_price_cents'] is not None:
        current_value = vehicle['sale_price_cents']
    depreciation = purchase - current_value if purchase and current_value is not None else None
    total = running_total + (depreciation if depreciation is not None else purchase)

    since = first_record_date(db, vehicle_id)
    days = max((today - since).days, 30) if since else None
    start_odometer = vehicle['purchase_odometer'] if vehicle['purchase_odometer'] is not None \
        else earliest_odometer(db, vehicle_id)
    odometer = latest_odometer(db, vehicle_id)
    miles = odometer - start_odometer if odometer is not None and start_odometer is not None else None
    if miles is not None and miles <= 0:
        miles = None

    by_year = []
    if since:
        for year in range(since.year, today.year + 1):
            start, end = datetime(year, 1, 1).date(), min(datetime(year, 12, 31).date(), today)
            year_running = running_costs_cents(db, vehicle_id, start.isoformat(), end.isoformat())
            year_fixed = fixed_costs_cents(db, vehicle_id, start, end)
            row = {'year': year, **{k: dollars(v) for k, v in year_running.items()},
                   'purchase': dollars(year_fixed.pop('Purchase', 0)),
                   'other': dollars(sum(year_fixed.values())),
                   'other_by_category': {k: dollars(v) for k, v in year_fixed.items()}}
            row['total'] = dollars(sum(year_running.values()) + round(row['purchase'] * 100)
                                   + round(row['other'] * 100))
            by_year.append(row)

    return {
        'since': since.isoformat() if since else None,
        'years': round(days / 365.25, 2) if days else None,
        'running': {**{k: dollars(v) for k, v in running.items()},
                    'by_category': {k: dollars(v) for k, v in fixed.items()},
                    'total': dollars(running_total)},
        'purchase': dollars(purchase),
        'current_value': dollars(current_value),
        'depreciation': dollars(depreciation),
        'purchase_counted_as': 'depreciation' if depreciation is not None else 'price',
        'total': dollars(total),
        'per_year': dollars(round(total / days * 365.25)) if days else None,
        'per_month': dollars(round(total / days * 365.25 / 12)) if days else None,
        'miles': miles,
        'start_odometer': start_odometer,
        'purchase_odometer': vehicle['purchase_odometer'],
        'cost_per_mile': round(total / 100 / miles, 3) if miles else None,
        'running_cost_per_mile': round(running_total / 100 / miles, 3) if miles else None,
        'by_year': by_year,
    }


def _require_vehicle(db, vehicle_id):
    vehicle = db.execute('SELECT * FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    if not vehicle:
        raise ApiError('Vehicle not found', 404)
    return vehicle
