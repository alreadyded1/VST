"""Guard rails for splitting app.py: route map stability, page endpoints, wsgi contract, and update.sh."""

import os
import shutil
import subprocess

import pytest

import app as app_module

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
needs_bash = pytest.mark.skipif(shutil.which('bash') is None, reason='needs bash')

EXPECTED_ROUTES = [
    ('/', ('GET',)),
    ('/admin', ('GET',)),
    ('/api/admin/backup/download', ('GET',)),
    ('/api/admin/backups', ('GET',)),
    ('/api/admin/backups', ('POST',)),
    ('/api/admin/backups/<name>', ('DELETE',)),
    ('/api/admin/backups/<name>', ('GET',)),
    ('/api/admin/backups/settings', ('POST',)),
    ('/api/auth/login', ('POST',)),
    ('/api/auth/logout', ('POST',)),
    ('/api/auth/refresh', ('POST',)),
    ('/api/change-password', ('POST',)),
    ('/api/dashboard', ('GET',)),
    ('/api/documents', ('GET',)),
    ('/api/documents', ('POST',)),
    ('/api/documents/<int:doc_id>', ('DELETE',)),
    ('/api/documents/<int:doc_id>', ('PUT',)),
    ('/api/fuel', ('GET',)),
    ('/api/fuel', ('POST',)),
    ('/api/fuel/<int:fuel_id>', ('DELETE',)),
    ('/api/fuel/<int:fuel_id>', ('GET',)),
    ('/api/fuel/<int:fuel_id>', ('PUT',)),
    ('/api/fuel/export-csv', ('GET',)),
    ('/api/fuel/import-csv', ('POST',)),
    ('/api/fuel/insights', ('GET',)),
    ('/api/fuel/template-csv', ('GET',)),
    ('/api/maintenance', ('GET',)),
    ('/api/maintenance/<int:type_id>', ('PUT',)),
    ('/api/ownership/compare', ('GET',)),
    ('/api/part-installs/<int:install_id>', ('DELETE',)),
    ('/api/part-installs/<int:install_id>', ('PUT',)),
    ('/api/part-purchases/<int:purchase_id>', ('DELETE',)),
    ('/api/part-purchases/<int:purchase_id>', ('PUT',)),
    ('/api/parts', ('GET',)),
    ('/api/parts', ('POST',)),
    ('/api/parts/<int:part_id>', ('DELETE',)),
    ('/api/parts/<int:part_id>', ('GET',)),
    ('/api/parts/<int:part_id>', ('PUT',)),
    ('/api/parts/<int:part_id>/installs', ('POST',)),
    ('/api/parts/<int:part_id>/purchases', ('POST',)),
    ('/api/parts/export-csv', ('GET',)),
    ('/api/profile/default-vehicle', ('PUT',)),
    ('/api/reminders', ('GET',)),
    ('/api/reminders', ('POST',)),
    ('/api/reminders/<int:reminder_id>', ('DELETE',)),
    ('/api/reminders/<int:reminder_id>', ('PUT',)),
    ('/api/reminders/<int:reminder_id>/snooze', ('DELETE',)),
    ('/api/reminders/<int:reminder_id>/snooze', ('POST',)),
    ('/api/search', ('GET',)),
    ('/api/service-types', ('GET',)),
    ('/api/service-types', ('POST',)),
    ('/api/service-types/<int:type_id>', ('DELETE',)),
    ('/api/service-types/<int:type_id>', ('PUT',)),
    ('/api/services', ('GET',)),
    ('/api/services', ('POST',)),
    ('/api/services/<int:service_id>', ('DELETE',)),
    ('/api/services/<int:service_id>', ('GET',)),
    ('/api/services/<int:service_id>', ('PUT',)),
    ('/api/services/export-csv', ('GET',)),
    ('/api/services/import-csv', ('POST',)),
    ('/api/services/search', ('GET',)),
    ('/api/services/template-csv', ('GET',)),
    ('/api/settings', ('GET',)),
    ('/api/settings', ('POST',)),
    ('/api/spec-fields', ('GET',)),
    ('/api/spec-fields', ('POST',)),
    ('/api/spec-fields/<int:field_id>', ('DELETE',)),
    ('/api/spec-fields/<int:field_id>', ('PUT',)),
    ('/api/spec-fields/order', ('PUT',)),
    ('/api/stats', ('GET',)),
    ('/api/tire-install-log', ('GET',)),
    ('/api/tire-rotations', ('GET',)),
    ('/api/tire-rotations', ('POST',)),
    ('/api/tire-rotations/<int:rotation_id>', ('DELETE',)),
    ('/api/tires', ('GET',)),
    ('/api/tires', ('POST',)),
    ('/api/tires/<int:tire_id>', ('DELETE',)),
    ('/api/tires/<int:tire_id>', ('PUT',)),
    ('/api/tires/<int:tire_id>/install', ('POST',)),
    ('/api/tires/<int:tire_id>/uninstall', ('POST',)),
    ('/api/tread-readings', ('GET',)),
    ('/api/tread-readings', ('POST',)),
    ('/api/tread-readings/<int:reading_id>', ('DELETE',)),
    ('/api/users', ('GET',)),
    ('/api/users', ('POST',)),
    ('/api/users/<int:user_id>', ('DELETE',)),
    ('/api/users/<int:user_id>/reset-password', ('POST',)),
    ('/api/vehicle', ('POST',)),
    ('/api/vehicle-costs/<int:cost_id>', ('DELETE',)),
    ('/api/vehicle-costs/<int:cost_id>', ('PUT',)),
    ('/api/vehicle/<int:vehicle_id>', ('DELETE',)),
    ('/api/vehicle/<int:vehicle_id>', ('GET',)),
    ('/api/vehicle/<int:vehicle_id>', ('PUT',)),
    ('/api/vehicle/<int:vehicle_id>/check-recalls', ('POST',)),
    ('/api/vehicle/<int:vehicle_id>/costs', ('POST',)),
    ('/api/vehicle/<int:vehicle_id>/details', ('GET',)),
    ('/api/vehicle/<int:vehicle_id>/driving-pace', ('GET',)),
    ('/api/vehicle/<int:vehicle_id>/driving-pace', ('PUT',)),
    ('/api/vehicle/<int:vehicle_id>/ownership', ('GET',)),
    ('/api/vehicle/<int:vehicle_id>/ownership-settings', ('PUT',)),
    ('/api/vehicle/<int:vehicle_id>/specs', ('PUT',)),
    ('/api/vehicle/<int:vehicle_id>/status', ('PUT',)),
    ('/api/vehicle/decode-vin/<vin>', ('GET',)),
    ('/api/vehicle/recalls', ('GET',)),
    ('/api/vehicle/recalls-by-vin/<vin>', ('GET',)),
    ('/api/vehicle/recalls/create-reminders', ('POST',)),
    ('/api/vehicles', ('GET',)),
    ('/api/vehicles/order', ('PUT',)),
    ('/api/vehicles/overview', ('GET',)),
    ('/api/vehicles/summary', ('GET',)),
    ('/api/warranties', ('GET',)),
    ('/costs', ('GET',)),
    ('/documents', ('GET',)),
    ('/fuel', ('GET',)),
    ('/login', ('GET', 'POST')),
    ('/logout', ('GET',)),
    ('/parts', ('GET',)),
    ('/profile', ('GET',)),
    ('/reminders', ('GET',)),
    ('/report', ('GET',)),
    ('/services', ('GET',)),
    ('/static/<path:filename>', ('GET',)),
    ('/supplies', ('GET',)),
    ('/tires', ('GET',)),
    ('/vehicle', ('GET',)),
    ('/vehicles', ('GET',)),
    ('/vehicles/<int:vehicle_id>', ('GET',)),
]

# Endpoints referenced by url_for() in templates or Python redirects
EXPECTED_PAGE_ENDPOINTS = {
    '/': 'index',
    '/login': 'login',
    '/logout': 'logout',
    '/profile': 'profile_page',
    '/admin': 'admin_page',
    '/parts': 'parts_page',
    '/supplies': 'supplies_page',
    '/vehicles': 'vehicles_page',
    '/vehicles/<int:vehicle_id>': 'vehicle_detail_page',
}


def test_url_map_matches_snapshot():
    actual = sorted(
        (r.rule, tuple(sorted(m for m in r.methods if m not in ('HEAD', 'OPTIONS'))))
        for r in app_module.app.url_map.iter_rules()
    )
    assert actual == EXPECTED_ROUTES


def test_page_endpoints_preserved_for_url_for():
    endpoints = {r.rule: r.endpoint for r in app_module.app.url_map.iter_rules()}
    for rule, expected_endpoint in EXPECTED_PAGE_ENDPOINTS.items():
        assert endpoints.get(rule) == expected_endpoint


def test_app_root_path_points_to_repo_root():
    assert os.path.abspath(app_module.app.root_path) == os.path.abspath(ROOT)


@needs_bash
def test_update_copy_app_files_syncs_vst_package_and_cleans_stale_files(tmp_path):
    install_dir = tmp_path / 'install'
    (install_dir / 'vst').mkdir(parents=True)
    (install_dir / 'vst' / 'stale_old_module.py').write_text('# stale\n')
    (install_dir / 'instance').mkdir()
    (install_dir / 'instance' / 'vehicle_tracker.db').write_text('keep-me')
    (install_dir / 'static' / 'uploads').mkdir(parents=True)
    (install_dir / 'static' / 'uploads' / 'receipt.pdf').write_text('keep-upload')

    src = tmp_path / 'src'
    (src / 'vst' / 'routes').mkdir(parents=True)
    (src / 'vst' / '__init__.py').write_text('')
    (src / 'vst' / 'routes' / '__init__.py').write_text('')
    (src / 'templates').mkdir()
    (src / 'templates' / 'index.html').write_text('<p>ok</p>')
    (src / 'static' / 'css').mkdir(parents=True)
    (src / 'static' / 'js').mkdir(parents=True)
    (src / 'static' / 'css' / 'style.css').write_text('body{}')
    (src / 'static' / 'js' / 'main.js').write_text('')
    (src / 'static' / 'favicon.svg').write_text('<svg/>')
    for fname in ('app.py', 'wsgi.py', 'gunicorn.conf.py', 'requirements.txt', 'update.sh', 'install.sh', 'README.md'):
        (src / fname).write_text('ok')

    env = dict(os.environ, INSTALL_DIR=str(install_dir))
    result = subprocess.run(
        ['bash', '-c', f'source "{ROOT}/update.sh" && copy_app_files "{src}"'],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (install_dir / 'vst' / '__init__.py').is_file()
    assert (install_dir / 'vst' / 'routes' / '__init__.py').is_file()
    assert not (install_dir / 'vst' / 'stale_old_module.py').exists()
    # Data and uploads are untouched
    assert (install_dir / 'instance' / 'vehicle_tracker.db').read_text() == 'keep-me'
    assert (install_dir / 'static' / 'uploads' / 'receipt.pdf').read_text() == 'keep-upload'
