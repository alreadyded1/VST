import io
import os

import app as app_module

TABLES_WITH_VEHICLE_ID = ['service_records', 'part_installs', 'fuel_records',
                          'service_reminders', 'documents', 'tires', 'tire_rotations',
                          'tread_readings', 'tire_install_log', 'vehicle_costs']


def _upload(name):
    return (io.BytesIO(b'%PDF-1.4 fake'), name)


def _populate(client, vehicle_id):
    """Create one row of everything for the vehicle, several with files attached."""
    client.put(f'/api/vehicle/{vehicle_id}',
               data={'manufacturer': 'Honda', 'model': 'Civic', 'year': 2020, 'picture': _upload('car.jpg')},
               content_type='multipart/form-data')
    r = client.post('/api/services', data={'vehicle_id': vehicle_id, 'date': '2026-01-01', 'cost': 50,
                                           'service_provider': 'Shop', 'receipt': _upload('svc.pdf')},
                    content_type='multipart/form-data')
    assert r.status_code == 200, r.get_json()
    r = client.post('/api/parts', data={'name': 'Oil', 'unit_cost': 5, 'quantity': 4,
                                        'receipt': _upload('part.pdf')},
                    content_type='multipart/form-data')
    assert r.status_code == 200, r.get_json()
    part_id = r.get_json()['id']
    r = client.post('/api/services', data={'vehicle_id': vehicle_id, 'date': '2026-01-02', 'cost': 10,
                                           'service_provider': 'Me',
                                           'parts': '[{"part_id": %d, "quantity": 3}]' % part_id})
    assert r.status_code == 200, r.get_json()
    client.post('/api/fuel', json={'vehicle_id': vehicle_id, 'date': '2026-01-01', 'odometer': 100,
                                   'gallons': 5, 'cost': 20})
    client.post('/api/reminders', json={'vehicle_id': vehicle_id, 'service_type': 'Oil change'})
    r = client.post(f'/api/vehicle/{vehicle_id}/costs', json={'category': 'Insurance', 'amount': 600,
                                                               'start_date': '2026-01-01', 'repeat': 'semiannual'})
    assert r.status_code == 200, r.get_json()
    r = client.post('/api/documents', data={'vehicle_id': vehicle_id, 'title': 'Title', 'category': 'Insurance',
                                            'file': _upload('doc.pdf')}, content_type='multipart/form-data')
    assert r.status_code == 200, r.get_json()
    r = client.post('/api/tires', json={'vehicle_id': vehicle_id, 'brand': 'Michelin'})
    tire_id = r.get_json()['id']
    client.post(f'/api/tires/{tire_id}/install', json={'date': '2026-01-01', 'odometer': 100})
    client.post('/api/tire-rotations', json={'vehicle_id': vehicle_id, 'date': '2026-01-01'})
    client.post('/api/tread-readings', json={'vehicle_id': vehicle_id, 'date': '2026-01-01'})


def _row_counts(vehicle_id):
    db = app_module.get_db()
    counts = {t: db.execute(f'SELECT COUNT(*) AS c FROM {t} WHERE vehicle_id = ?', (vehicle_id,)).fetchone()['c']
              for t in TABLES_WITH_VEHICLE_ID}
    db.close()
    return counts


def test_delete_vehicle_removes_all_rows_and_files(client, vehicle_id):
    _populate(client, vehicle_id)
    before = _row_counts(vehicle_id)
    assert all(before[t] >= 1 for t in TABLES_WITH_VEHICLE_ID), before

    uploads = os.path.join(app_module.app.static_folder, 'uploads')
    files_before = {os.path.join(d, f) for d, _, fs in os.walk(uploads) for f in fs}
    assert len(files_before) >= 3, files_before

    r = client.delete(f'/api/vehicle/{vehicle_id}')
    assert r.status_code == 200

    after = _row_counts(vehicle_id)
    assert all(v == 0 for v in after.values()), after
    # Parts are a shared shelf: the part, its receipt and what was used
    # from it all outlive the vehicle
    files_after = {os.path.basename(f) for d, _, fs in os.walk(uploads) for f in fs}
    assert len(files_after) == 1 and files_after.pop().endswith('part.pdf')
    part = client.get('/api/parts').get_json()[0]
    assert part['in_stock'] == 1
    assert part['installs'][0]['vehicle_id'] is None
    assert part['installs'][0]['service_id'] is None


def test_delete_unknown_vehicle_404(client):
    assert client.delete('/api/vehicle/9999').status_code == 404


def test_delete_service_removes_receipt(client, vehicle_id):
    r = client.post('/api/services', data={'vehicle_id': vehicle_id, 'date': '2026-01-01', 'cost': 50,
                                           'service_provider': 'Shop', 'receipt': _upload('svc.pdf')},
                    content_type='multipart/form-data')
    service_id = r.get_json()['id']
    path = client.get(f'/api/services/{service_id}').get_json()['receipt_path']
    full = os.path.join(app_module.app.static_folder, path)
    assert os.path.exists(full)

    client.delete(f'/api/services/{service_id}')
    assert not os.path.exists(full)


def test_foreign_keys_enabled_and_reject_orphan_references(client):
    import sqlite3
    import pytest

    db = app_module.get_db()
    try:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                'INSERT INTO fuel_records (vehicle_id, date, gallons, cost_cents, odometer, station) '
                "VALUES (99999, '2026-01-01', 10, 3500, 1000, 'Station')"
            )
    finally:
        db.close()

    # API requests with a nonexistent parent return a clean 400 JSON error
    r = client.post('/api/fuel', json={
        'vehicle_id': 99999, 'date': '2026-01-01', 'odometer': 1000, 'gallons': 10, 'cost': 35,
    })
    assert r.status_code == 400
    assert 'error' in r.get_json()


def test_delete_service_and_vehicle_with_legacy_supply_rows(client, vehicle_id):
    """Upgraded pre-v3 databases may still hold rows in retired supplies/supply_units/service_supplies."""
    r = client.post('/api/services', data={
        'vehicle_id': vehicle_id, 'date': '2025-01-01', 'cost': 40, 'service_provider': 'Shop',
    })
    service_id = r.get_json()['id']

    db = app_module.get_db()
    cur = db.execute(
        "INSERT INTO supplies (vehicle_id, name, cost, quantity) VALUES (?, 'Legacy Filter', 12.0, 2)",
        (vehicle_id,),
    )
    supply_id = cur.lastrowid
    db.execute(
        'INSERT INTO service_supplies (service_id, supply_id, quantity_used) VALUES (?, ?, 1)',
        (service_id, supply_id),
    )
    db.execute(
        "INSERT INTO supply_units (supply_id, vehicle_id, status, installed_service_id) VALUES (?, ?, 'installed', ?)",
        (supply_id, vehicle_id, service_id),
    )
    db.commit()
    db.close()

    assert client.delete(f'/api/services/{service_id}').status_code == 200
    assert client.delete(f'/api/vehicle/{vehicle_id}').status_code == 200
