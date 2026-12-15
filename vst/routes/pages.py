"""HTML page routes and template context processors.

Registered directly on the Flask app so endpoint names used by url_for()
('index', 'login', 'profile_page', 'parts_page', etc.) stay unchanged.
"""

from flask import flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from vst.auth import (
    DEFAULT_ADMIN_PASSWORD,
    User,
    _too_many_attempts_message,
    admin_required,
    authenticate,
    default_admin_password_active,
)
from vst.db import ACTIVE_VEHICLE, get_db, get_setting
from vst.extensions import app


@app.route('/login', methods=['GET', 'POST'])
def login():
    """User login"""
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    status = 200
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user, retry_after = authenticate(username, password)

        if user:
            login_user(User(user['id'], user['username'], user['is_admin']))
            session['apply_default_vehicle'] = True
            if password == DEFAULT_ADMIN_PASSWORD:
                # Nag on every page (see base.html) until it's changed
                session['default_password'] = True
                return redirect(url_for('profile_page'))
            next_page = request.args.get('next', '')
            # Only follow same-site paths; '//host' and '/\host' are
            # protocol-relative URLs that browsers send off-site
            if not next_page.startswith('/') or next_page.startswith(('//', '/\\')):
                next_page = url_for('index')
            return redirect(next_page)
        elif retry_after:
            flash(_too_many_attempts_message(retry_after), 'error')
            status = 429
        else:
            flash('Invalid username or password', 'error')

    # The hint is only useful (and only shown) while the default still works
    show_creds = (get_setting('show_default_credentials', '1') == '1'
                  and default_admin_password_active())
    return render_template('login.html', show_default_credentials=show_creds), status


@app.route('/logout')
@login_required
def logout():
    """User logout"""
    logout_user()
    session.pop('default_password', None)
    return redirect(url_for('login'))


@app.route('/profile')
@login_required
def profile_page():
    """User profile page"""
    return render_template('profile.html')


@app.route('/admin')
@login_required
@admin_required
def admin_page():
    """Admin panel page"""
    return render_template('admin.html')


@app.route('/')
@login_required
def index():
    """Main dashboard"""
    return render_template('index.html')


@app.route('/vehicle')
@login_required
def vehicle_page():
    """Vehicle profile page (legacy - redirects to vehicles)"""
    return render_template('vehicles.html')


@app.route('/vehicles')
@login_required
def vehicles_page():
    """Vehicles management page"""
    return render_template('vehicles.html')


@app.route('/vehicles/<int:vehicle_id>')
@login_required
def vehicle_detail_page(vehicle_id):
    """Everything about one vehicle"""
    return render_template('vehicle_detail.html', vehicle_id=vehicle_id)


@app.route('/services')
@login_required
def services_page():
    """Service records page"""
    return render_template('services.html')


@app.route('/parts')
@login_required
def parts_page():
    """Parts shelf and warranties page"""
    return render_template('parts.html')


@app.route('/supplies')
@login_required
def supplies_page():
    """Old address of the parts page"""
    return redirect(url_for('parts_page'))


@app.route('/fuel')
@login_required
def fuel_page():
    """Fuel tracker page"""
    return render_template('fuel.html')


@app.route('/reminders')
@login_required
def reminders_page():
    """Service reminders page"""
    return render_template('reminders.html')


@app.route('/documents')
@login_required
def documents_page():
    """Documents and notes page"""
    return render_template('documents.html')


@app.route('/report')
@login_required
def report_page():
    """Printable vehicle report page"""
    return render_template('report.html')


@app.route('/costs')
@login_required
def costs_page():
    """Cost of ownership page"""
    return render_template('costs.html')


@app.route('/tires')
@login_required
def tires_page():
    """Tire log page"""
    return render_template('tires.html')


@app.context_processor
def inject_default_vehicle():
    """The signed-in user's default vehicle for base.html, and whether to
    select it now (just after signing in)"""
    if not current_user.is_authenticated:
        return {}
    db = get_db()
    default = db.execute(f'''SELECT v.id FROM users u JOIN vehicle v ON v.id = u.default_vehicle_id
                             WHERE u.id = ? AND {ACTIVE_VEHICLE.replace('status', 'v.status')}''',
                         (current_user.id,)).fetchone()
    db.close()
    return {'default_vehicle_id': default['id'] if default else None,
            'apply_default_vehicle': session.pop('apply_default_vehicle', False)}
