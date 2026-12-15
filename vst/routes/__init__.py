"""Register all page routes and API blueprints on the Flask app."""

from vst.routes import (
    admin,
    auth,
    costs,
    dashboard,
    documents,
    fuel,
    pages,  # noqa: F401 - registers page routes and context processor on app
    parts,
    reminders,
    services,
    tires,
    vehicles,
)


def register_routes(flask_app):
    for blueprint in (
        auth.bp,
        vehicles.bp,
        services.bp,
        parts.bp,
        fuel.bp,
        reminders.bp,
        documents.bp,
        dashboard.bp,
        tires.bp,
        costs.bp,
        admin.bp,
    ):
        flask_app.register_blueprint(blueprint)
