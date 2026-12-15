"""All-vehicle dashboard, stats, global search, and app settings routes."""

from datetime import datetime

from flask import Blueprint, jsonify, request

from vst.auth import api_admin_required, api_login_required
from vst.db import ACTIVE_VEHICLE, PARTS_CENTS_SQL, VEHICLE_ORDER, get_db, get_setting, set_setting
from vst.extensions import _parse_date
from vst.fuel_math import (
    annotate_fuel_records,
    driving_pace,
    latest_odometer,
    projected_date,
    weighted_avg_mpg,
)
from vst.money import dollars
from vst.ownership import fixed_costs_cents
from vst.routes.parts import build_parts, load_installs
from vst.routes.reminders import reminder_snoozed
from vst.routes.services import SERVICE_SELECT, SERVICE_TEXT_MATCH
from vst.routes.tires import tread_status

bp = Blueprint('dashboard', __name__)


ATTENTION_SOON_DAYS = 30


ATTENTION_SOON_MILES = 500


ATTENTION_ORDER = {'overdue': 0, 'soon': 1, 'info': 2}


def _short_date(iso):
    """'2026-11-17' as 'Nov 17, 2026', for text the dashboard shows as is"""
    when = _parse_date(iso)
    return f"{when.strftime('%b')} {when.day}, {when.year}" if when else (iso or '')


def _vehicle_name(vehicle):
    return vehicle['nickname'] or f"{vehicle['year']} {vehicle['manufacturer']} {vehicle['model']}"


def _spend_cents(db, start_date, vehicle_id=None):
    """What was spent on or after a date (up to today), in cents, by kind.
    Service spend includes the parts used; parts still on the shelf aren't
    spend yet."""
    where = ' AND vehicle_id = :v' if vehicle_id else ''
    params = {'d': start_date, 'v': vehicle_id}
    fuel = db.execute(f'SELECT COALESCE(SUM(cost_cents), 0) AS c FROM fuel_records WHERE date >= :d{where}',
                      params).fetchone()['c']
    service = db.execute(f'''SELECT COALESCE(SUM(s.cost_cents + {PARTS_CENTS_SQL}), 0) AS c
                             FROM service_records s WHERE s.date >= :d{where.replace('vehicle_id', 's.vehicle_id')}''',
                         params).fetchone()['c']
    tires = db.execute(f'''SELECT COALESCE(SUM(purchase_price_cents), 0) AS c FROM tires
                           WHERE purchase_date >= :d{where}''', params).fetchone()['c']
    fuel, service, tires = int(fuel), int(service), int(tires)
    # Insurance, registration, tax, loan payments and the like. The purchase
    # price itself is left out: it would swamp the month it fell in.
    vehicle_ids = [vehicle_id] if vehicle_id else [v['id'] for v in db.execute('SELECT id FROM vehicle')]
    other = sum(sum(fixed_costs_cents(db, vid, _parse_date(start_date), include_purchase=False).values())
                for vid in vehicle_ids)
    return {'fuel': fuel, 'service': service, 'tires': tires, 'other': other,
            'total': fuel + service + tires + other}


def _spend_dollars(cents):
    return {key: dollars(value) for key, value in cents.items()}


def vehicle_attention(db, vehicle, today):
    """Things about one vehicle worth acting on, as a list of
    {severity, kind, title, detail, link}"""
    vehicle_id = vehicle['id']
    odometer = latest_odometer(db, vehicle_id)
    pace = driving_pace(db, vehicle_id)['effective_miles_per_year']
    items = []

    def add(severity, kind, title, detail, link):
        items.append({'severity': severity, 'kind': kind, 'title': title, 'detail': detail, 'link': link,
                      'vehicle_id': vehicle_id, 'vehicle_name': _vehicle_name(vehicle)})

    for r in db.execute('SELECT * FROM service_reminders WHERE vehicle_id = ? AND completed = 0',
                        (vehicle_id,)).fetchall():
        if reminder_snoozed(r, today, odometer):
            continue
        overdue = soon = False
        parts = []
        due = _parse_date(r['due_date'])
        if due:
            days = (due - today).days
            overdue = overdue or days < 0
            soon = soon or days <= ATTENTION_SOON_DAYS
            parts.append(f'{-days} days overdue' if days < 0 else 'due today' if days == 0 else f'due in {days} days')
        if r['due_mileage'] is not None and odometer is not None:
            miles = r['due_mileage'] - odometer
            overdue = overdue or miles < 0
            soon = soon or miles <= ATTENTION_SOON_MILES
            text = f'{-miles:,} miles over' if miles < 0 else f'{miles:,} miles to go'
            expected = projected_date(r['due_mileage'], odometer, pace, today)
            if expected and (not due or expected < r['due_date']):
                text += f', expected around {_short_date(expected)}'
            parts.append(text)
        if overdue or soon:
            add('overdue' if overdue else 'soon', 'reminder', r['service_type'], ' · '.join(parts), '/reminders')

    for install in load_installs(db, 'pi.vehicle_id = ? AND pi.removed_date IS NULL', (vehicle_id,)):
        w = install['warranty']
        if w and w['status'] == 'expiring':
            left = []
            if w['expires_on']:
                left.append(f"ends {_short_date(w['expires_on'])}")
            if w['miles_remaining'] is not None:
                left.append(f"{w['miles_remaining']:,} miles left")
            add('soon', 'warranty', f"Warranty ending: {install['part_name']}", ' · '.join(left), '/parts')

    for tire in db.execute('SELECT * FROM tires WHERE vehicle_id = ? AND is_installed = 1', (vehicle_id,)).fetchall():
        reading = db.execute('SELECT * FROM tread_readings WHERE tire_id = ? ORDER BY date DESC, id DESC LIMIT 1',
                             (tire['id'],)).fetchone()
        lowest, status = tread_status(reading) if reading else (None, None)
        name = f"{tire['brand']} {tire['model'] or ''}".strip()
        if status == 'replace':
            add('overdue', 'tires', f'Replace tires: {name}',
                f'Tread down to {lowest:g}/32" on {_short_date(reading["date"])}', '/tires')
        elif status == 'marginal':
            add('soon', 'tires', f'Tires wearing thin: {name}',
                f'Tread down to {lowest:g}/32" on {_short_date(reading["date"])}', '/tires')

    notes = annotate_fuel_records(db, vehicle_id)
    last_tank = db.execute('''SELECT id, mpg, date FROM fuel_records WHERE vehicle_id = ? AND mpg > 0
                              ORDER BY odometer DESC, date DESC LIMIT 1''', (vehicle_id,)).fetchone()
    if last_tank and notes.get(last_tank['id'], {}).get('low_economy'):
        add('info', 'fuel', 'Fuel economy dropped',
            f"Last tank {last_tank['mpg']:g} MPG against a recent {notes[last_tank['id']]['recent_avg_mpg']:g}",
            '/fuel')
    return items


@bp.route('/api/dashboard', methods=['GET'])
@api_login_required
def get_dashboard():
    """Everything the dashboard shows, for all vehicles in one call"""
    today = datetime.now().date()
    month_start = today.replace(day=1).isoformat()
    year_start = today.replace(month=1, day=1).isoformat()
    db = get_db()
    vehicles = db.execute(f'SELECT * FROM vehicle WHERE {ACTIVE_VEHICLE} {VEHICLE_ORDER}').fetchall()

    attention = []
    cards = []
    for vehicle in vehicles:
        items = vehicle_attention(db, vehicle, today)
        attention.extend(items)
        last_service = db.execute('SELECT MAX(date) AS d FROM service_records WHERE vehicle_id = ?',
                                  (vehicle['id'],)).fetchone()['d']
        cards.append({
            'id': vehicle['id'],
            'name': _vehicle_name(vehicle),
            'description': f"{vehicle['year']} {vehicle['manufacturer']} {vehicle['model']}",
            'picture': vehicle['picture'],
            'current_odometer': latest_odometer(db, vehicle['id']),
            'avg_mpg': weighted_avg_mpg(db, vehicle['id']),
            'last_service': last_service,
            'spend_this_year': _spend_dollars(_spend_cents(db, year_start, vehicle['id'])),
            'overdue': sum(1 for i in items if i['severity'] == 'overdue'),
            'soon': sum(1 for i in items if i['severity'] == 'soon'),
        })

    # Parts are one shelf for every vehicle
    for part in build_parts(db):
        if part['low_stock']:
            attention.append({'severity': 'soon', 'kind': 'stock', 'title': f"Low stock: {part['name']}",
                              'detail': f"{part['in_stock']:g} left (re-order at {part['reorder_threshold']:g})",
                              'link': '/parts', 'vehicle_id': None, 'vehicle_name': None})
    attention.sort(key=lambda i: (ATTENTION_ORDER[i['severity']], i['vehicle_name'] or '', i['title']))

    names = {v['id']: _vehicle_name(v) for v in db.execute('SELECT * FROM vehicle').fetchall()}
    recent = []
    for s in db.execute(f'{SERVICE_SELECT} ORDER BY s.date DESC, s.id DESC LIMIT 8').fetchall():
        recent.append({'kind': 'service', 'date': s['date'], 'vehicle_id': s['vehicle_id'],
                       'vehicle_name': names.get(s['vehicle_id']),
                       'title': s['service_types'] or s['repairs_completed'] or s['service_provider'],
                       'amount': dollars(int(s['cost_cents'] or 0) + round((s['supplies_cost'] or 0) * 100)),
                       'link': '/services'})
    for f in db.execute('SELECT * FROM fuel_records ORDER BY date DESC, id DESC LIMIT 8').fetchall():
        recent.append({'kind': 'fuel', 'date': f['date'], 'vehicle_id': f['vehicle_id'],
                       'vehicle_name': names.get(f['vehicle_id']),
                       'title': f"{f['gallons']:g} gal" + (f" at {f['station']}" if f['station'] else '')
                                + (f" · {f['mpg']:g} MPG" if f['mpg'] else ''),
                       'amount': dollars(f['cost_cents']), 'link': '/fuel'})
    recent.sort(key=lambda r: r['date'] or '', reverse=True)

    result = {
        'today': today.isoformat(),
        'attention': attention,
        'spend': {'this_month': _spend_dollars(_spend_cents(db, month_start)),
                  'this_year': _spend_dollars(_spend_cents(db, year_start))},
        'vehicles': cards,
        'recent': recent[:8],
    }
    db.close()
    return jsonify(result)


@bp.route('/api/stats', methods=['GET'])
@api_login_required
def get_stats():
    """Get dashboard statistics for a vehicle"""
    vehicle_id = request.args.get('vehicle_id')
    db = get_db()

    if not vehicle_id:
        # Get the first vehicle if none specified
        vehicle = db.execute('SELECT id FROM vehicle ORDER BY created_at ASC LIMIT 1').fetchone()
        if not vehicle:
            db.close()
            return jsonify({
                'total_services': 0,
                'total_spent': 0,
                'avg_mpg': 0,
                'pending_reminders': 0
            })
        vehicle_id = vehicle['id']

    stats = {}

    # Total services
    result = db.execute('SELECT COUNT(*) as count FROM service_records WHERE vehicle_id = ?',
                       (vehicle_id,)).fetchone()
    stats['total_services'] = result['count']

    # Total spent on services, including parts used (matches the
    # per-service totals shown on the Services page)
    result = db.execute(f'''SELECT COALESCE(SUM(s.cost_cents + {PARTS_CENTS_SQL}), 0) AS total
                            FROM service_records s WHERE s.vehicle_id = ?''', (vehicle_id,)).fetchone()
    stats['total_spent'] = dollars(int(result['total']))

    stats['avg_mpg'] = weighted_avg_mpg(db, vehicle_id) or 0

    # Pending reminders
    result = db.execute('SELECT COUNT(*) as count FROM service_reminders WHERE vehicle_id = ? AND completed = 0',
                       (vehicle_id,)).fetchone()
    stats['pending_reminders'] = result['count']

    db.close()
    return jsonify(stats)


@bp.route('/api/search', methods=['GET'])
@api_login_required
def global_search():
    """Search across all sections for the selected vehicle"""
    query = request.args.get('q', '').strip()
    vehicle_id = request.args.get('vehicle_id')

    if not query or len(query) < 2:
        return jsonify({'results': {}})

    like = f'%{query}%'
    db = get_db()
    results = {}

    # Service records
    where = 'WHERE ' + SERVICE_TEXT_MATCH
    service_params = {'q': like.lower()}
    if vehicle_id:
        where += ' AND s.vehicle_id = :vehicle_id'
        service_params['vehicle_id'] = vehicle_id
    rows = db.execute(f'{SERVICE_SELECT} {where} ORDER BY s.date DESC LIMIT 10', service_params).fetchall()
    if rows:
        results['services'] = [{'id': r['id'], 'date': r['date'], 'label': r['service_provider'],
                                 'sub': r['service_types'] or r['repairs_completed'] or '',
                                 'cost': r['cost']} for r in rows]

    # Fuel records
    base = 'FROM fuel_records WHERE LOWER(station) LIKE ?'
    params = (like,)
    if vehicle_id:
        base += ' AND vehicle_id = ?'
        params += (vehicle_id,)
    rows = db.execute(f'SELECT id, date, station, gallons, cost_cents {base} ORDER BY date DESC LIMIT 10', params).fetchall()
    if rows:
        results['fuel'] = [{'id': r['id'], 'date': r['date'], 'label': r['station'],
                             'sub': f"{r['gallons']:g} gal — ${dollars(r['cost_cents']):.2f}"} for r in rows]

    # Parts (one shared shelf, so not filtered by vehicle)
    rows = db.execute('''
        SELECT p.id, p.name, p.brand, p.part_number,
               COALESCE((SELECT SUM(quantity) FROM part_purchases WHERE part_id = p.id), 0)
             - COALESCE((SELECT SUM(pi.quantity) FROM part_installs pi
                         JOIN part_purchases pp ON pp.id = pi.purchase_id
                         WHERE pp.part_id = p.id), 0) AS in_stock
        FROM parts p
        WHERE LOWER(p.name) LIKE ? OR LOWER(p.part_number) LIKE ? OR LOWER(p.brand) LIKE ?
           OR LOWER(p.notes) LIKE ? OR LOWER(p.category) LIKE ?
        ORDER BY p.name LIMIT 10''', (like, like, like, like, like)).fetchall()
    if rows:
        results['parts'] = [{'id': r['id'], 'label': r['name'],
                             'sub': ' '.join(filter(None, [r['brand'], r['part_number']])),
                             'qty': round(r['in_stock'], 4)} for r in rows]

    # Reminders
    base = 'FROM service_reminders WHERE (LOWER(service_type) LIKE ? OR LOWER(notes) LIKE ?)'
    params = (like, like)
    if vehicle_id:
        base += ' AND vehicle_id = ?'
        params += (vehicle_id,)
    rows = db.execute(f'SELECT id, service_type, due_date, notes, completed {base} ORDER BY completed, due_date LIMIT 10', params).fetchall()
    if rows:
        results['reminders'] = [{'id': r['id'], 'label': r['service_type'],
                                  'sub': r['due_date'] or '', 'completed': r['completed']} for r in rows]

    # Documents
    base = 'FROM documents WHERE (LOWER(title) LIKE ? OR LOWER(category) LIKE ? OR LOWER(notes) LIKE ?)'
    params = (like, like, like)
    if vehicle_id:
        base += ' AND vehicle_id = ?'
        params += (vehicle_id,)
    rows = db.execute(f'SELECT id, title, category, notes {base} ORDER BY created_at DESC LIMIT 10', params).fetchall()
    if rows:
        results['documents'] = [{'id': r['id'], 'label': r['title'],
                                  'sub': r['category']} for r in rows]

    # Tires
    base = 'FROM tires WHERE (LOWER(brand) LIKE ? OR LOWER(model) LIKE ? OR LOWER(size) LIKE ? OR LOWER(notes) LIKE ?)'
    params = (like, like, like, like)
    if vehicle_id:
        base += ' AND vehicle_id = ?'
        params += (vehicle_id,)
    rows = db.execute(f'SELECT id, brand, model, size, season {base} ORDER BY is_installed DESC LIMIT 10', params).fetchall()
    if rows:
        results['tires'] = [{'id': r['id'], 'label': f"{r['brand']} {r['model'] or ''}".strip(),
                              'sub': ' '.join(filter(None, [r['size'], r['season']]))} for r in rows]

    db.close()
    return jsonify({'results': results, 'query': query})


@bp.route('/api/settings', methods=['GET'])
@api_admin_required
def get_settings():
    """Get all settings"""
    return jsonify({
        'show_default_credentials': get_setting('show_default_credentials', '1') == '1'
    })


@bp.route('/api/settings', methods=['POST'])
@api_admin_required
def update_settings():
    """Update settings"""
    data = request.json
    if 'show_default_credentials' in data:
        set_setting('show_default_credentials', '1' if data['show_default_credentials'] else '0')
    return jsonify({'success': True})
