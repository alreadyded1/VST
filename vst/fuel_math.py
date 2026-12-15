"""Fuel economy (weighted MPG, partial fill-ups), odometer, and driving-pace calculations."""

from datetime import datetime, timedelta

from vst.extensions import _parse_date
from vst.money import dollars


FUEL_GRADES = ('Regular', 'Mid-grade', 'Premium', 'Diesel', 'E85')

ECONOMY_DROP_RATIO = 0.85

ECONOMY_BASELINE_TANKS = 5

ECONOMY_MIN_TANKS = 3

FUEL_PERIODS = ('30d', 'ytd', '12m', 'all')

PACE_MIN_DAYS = 30


def weighted_avg_mpg(db, vehicle_id):
    """Average MPG as total miles / total gallons over the full-tank spans
    that have an MPG, or None. A plain average of per-tank MPG would let a
    short span count as much as a long one."""
    row = db.execute('''SELECT SUM(trip_miles) * 1.0 / SUM(trip_gallons) AS avg
                        FROM fuel_records
                        WHERE vehicle_id = ? AND mpg > 0 AND trip_gallons > 0''',
                     (vehicle_id,)).fetchone()
    return round(row['avg'], 2) if row['avg'] else None


def latest_odometer(db, vehicle_id):
    """Latest known odometer for a vehicle, from service or fuel records"""
    row = db.execute('''
        SELECT MAX(odo) AS odo FROM (
            SELECT MAX(odometer) AS odo FROM service_records WHERE vehicle_id = ? AND odometer IS NOT NULL
            UNION ALL
            SELECT MAX(odometer) AS odo FROM fuel_records WHERE vehicle_id = ?
        )
    ''', (vehicle_id, vehicle_id)).fetchone()
    return row['odo'] if row else None


def recalculate_mpg(db, vehicle_id):
    """Recompute MPG for every fuel record of a vehicle, in odometer order.

    Only a full tank gets an MPG: the miles since the previous full tank
    divided by all the fuel added since then (this fill-up plus any partial
    ones in between). The first record, or any full tank after a gap, is
    just the starting point for the next span. A record flagged
    missed_fillup breaks the chain, since fuel went in that was never
    logged: it gets no MPG and, if it filled the tank, becomes the new
    starting point. Called after any insert/update/delete so out-of-order
    entries and deletions can't leave stale values behind."""
    records = db.execute('''SELECT id, odometer, gallons, missed_fillup, full_tank FROM fuel_records
                            WHERE vehicle_id = ? ORDER BY odometer, date, id''',
                         (vehicle_id,)).fetchall()
    anchor = None        # odometer at the last full tank, or None if unknown
    pending = 0.0        # gallons added since then
    for rec in records:
        full = rec['full_tank'] is None or bool(rec['full_tank'])
        gallons = rec['gallons'] or 0
        mpg = trip_miles = trip_gallons = None
        if rec['missed_fillup']:
            anchor = rec['odometer'] if full else None
            pending = 0.0
        elif anchor is None:
            if full:
                anchor = rec['odometer']
                pending = 0.0
        else:
            pending += gallons
            if full:
                miles = rec['odometer'] - anchor
                if miles > 0 and pending > 0:
                    mpg = round(miles / pending, 2)
                    trip_miles, trip_gallons = miles, round(pending, 3)
                anchor = rec['odometer']
                pending = 0.0
        db.execute('UPDATE fuel_records SET mpg = ?, trip_miles = ?, trip_gallons = ? WHERE id = ?',
                   (mpg, trip_miles, trip_gallons, rec['id']))


def annotate_fuel_records(db, vehicle_id):
    """Per-record figures that depend on a vehicle's other fill-ups, keyed by
    record id:
      distance        miles since the previous fill-up of any kind
      recent_avg_mpg  economy over the few tanks before this one
      low_economy     True when this tank is well below that"""
    rows = db.execute('''SELECT id, odometer, mpg, trip_miles, trip_gallons FROM fuel_records
                         WHERE vehicle_id = ? ORDER BY odometer, date, id''', (vehicle_id,)).fetchall()
    notes = {}
    previous_odometer = None
    tanks = []   # (trip_miles, trip_gallons) of earlier tanks with an MPG
    for row in rows:
        distance = row['odometer'] - previous_odometer if previous_odometer is not None else None
        previous_odometer = row['odometer']
        recent = None
        low = False
        if row['mpg']:
            baseline = tanks[-ECONOMY_BASELINE_TANKS:]
            if len(baseline) >= ECONOMY_MIN_TANKS:
                recent = round(sum(m for m, _ in baseline) / sum(g for _, g in baseline), 2)
                low = row['mpg'] < recent * ECONOMY_DROP_RATIO
            tanks.append((row['trip_miles'], row['trip_gallons']))
        notes[row['id']] = {'distance': distance if distance and distance > 0 else None,
                            'recent_avg_mpg': recent, 'low_economy': low}
    return notes


def driving_pace(db, vehicle_id):
    """A vehicle's miles per year: what was set, what the records suggest,
    and which of the two is in effect (set wins)."""
    vehicle = db.execute('SELECT miles_per_year FROM vehicle WHERE id = ?', (vehicle_id,)).fetchone()
    chosen = vehicle['miles_per_year'] if vehicle else None

    readings = db.execute('''SELECT date, odometer FROM service_records
                             WHERE vehicle_id = :v AND odometer IS NOT NULL
                             UNION ALL
                             SELECT date, odometer FROM fuel_records WHERE vehicle_id = :v
                             ORDER BY date, odometer''', {'v': vehicle_id}).fetchall()
    readings = [(d, r['odometer']) for r in readings for d in [_parse_date(r['date'])] if d]
    estimate = None
    if readings:
        latest = readings[-1][0]
        # The last year of driving if there's enough of it, else everything
        recent = [r for r in readings if (latest - r[0]).days <= 365]
        for window in (recent, readings):
            days = (window[-1][0] - window[0][0]).days
            miles = window[-1][1] - window[0][1]
            if days >= PACE_MIN_DAYS and miles > 0:
                estimate = round(miles / days * 365)
                break

    return {
        'miles_per_year': chosen,
        'estimated_miles_per_year': estimate,
        'effective_miles_per_year': chosen or estimate,
        'source': 'set' if chosen else 'estimated' if estimate else None,
    }


def projected_date(due_mileage, current_odometer, miles_per_year, today=None):
    """When the odometer should reach `due_mileage` at the vehicle's pace, or
    None if that can't be said (no pace, no reading, or already past it)."""
    if due_mileage is None or current_odometer is None or not miles_per_year:
        return None
    remaining = due_mileage - current_odometer
    if remaining <= 0:
        return None
    days = remaining / (miles_per_year / 365)
    if days > 3650:
        return None
    return ((today or datetime.now().date()) + timedelta(days=round(days))).isoformat()
