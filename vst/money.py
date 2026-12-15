"""Whole-cent money conversions and one-time schema migration."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from vst.extensions import ApiError

# Every amount is stored as a whole number of cents, in a column whose name
# ends in _cents, and added up as integers. Dollars only exist at the edge:
# the API and CSV files take and give dollars, converted here. That way a
# total is always exactly the sum of its parts, which sums of decimal
# fractions (0.10 + 0.20) do not guarantee.

# (table, old dollar column, new cents column)
MONEY_COLUMNS = [
    ('service_records', 'cost', 'cost_cents'),
    ('service_items', 'cost', 'cost_cents'),
    ('part_purchases', 'unit_cost', 'unit_cost_cents'),
    ('fuel_records', 'cost', 'cost_cents'),
    ('tires', 'purchase_price', 'purchase_price_cents'),
]


def to_cents(amount):
    """Dollars (number or text) to whole cents, half a cent rounding up.
    None stays None."""
    if amount is None:
        return None
    try:
        return int((Decimal(str(amount)) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        raise ApiError('Amount must be a number')


def dollars(cents):
    """Whole cents to dollars for the API. None stays None."""
    return None if cents is None else round(cents / 100, 2)


def migrate_money_to_cents(db):
    """One-time, per column: rename a dollar column to its _cents name and
    convert what it holds. Rename and conversion happen in one transaction,
    and a column that already has its new name is skipped, so this can't
    half-apply or run twice."""
    for table, old, new in MONEY_COLUMNS:
        columns = [row['name'] for row in db.execute(f'PRAGMA table_info({table})')]
        if old not in columns or new in columns:
            continue
        db.commit()
        db.execute('BEGIN')
        try:
            db.execute(f'ALTER TABLE {table} RENAME COLUMN {old} TO {new}')
            db.execute(f'UPDATE {table} SET {new} = CAST(ROUND({new} * 100) AS INTEGER) WHERE {new} IS NOT NULL')
            db.execute('COMMIT')
        except Exception:
            db.execute('ROLLBACK')
            raise
