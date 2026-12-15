"""Vehicle document storage routes."""

from flask import Blueprint, jsonify, request

from vst.auth import api_login_required
from vst.db import get_db
from vst.extensions import remove_upload, save_upload

bp = Blueprint('documents', __name__)


@bp.route('/api/documents', methods=['GET'])
@api_login_required
def get_documents():
    """Get all documents for a vehicle"""
    vehicle_id = request.args.get('vehicle_id')
    if not vehicle_id:
        return jsonify({'error': 'vehicle_id is required'}), 400
    db = get_db()
    docs = db.execute(
        'SELECT * FROM documents WHERE vehicle_id = ? ORDER BY created_at DESC',
        (vehicle_id,)
    ).fetchall()
    db.close()
    return jsonify([dict(row) for row in docs])


@bp.route('/api/documents', methods=['POST'])
@api_login_required
def add_document():
    """Add a new document"""
    data = request.form
    vehicle_id = data.get('vehicle_id')
    title = data.get('title')
    category = data.get('category')

    if not vehicle_id or not title or not category:
        return jsonify({'error': 'vehicle_id, title, and category are required'}), 400

    file_path = save_upload('file', 'documents')

    db = get_db()
    cursor = db.execute(
        'INSERT INTO documents (vehicle_id, title, category, notes, file_path) VALUES (?, ?, ?, ?, ?)',
        (vehicle_id, title, category, data.get('notes', ''), file_path)
    )
    doc_id = cursor.lastrowid
    db.commit()
    db.close()
    return jsonify({'success': True, 'id': doc_id})


@bp.route('/api/documents/<int:doc_id>', methods=['PUT'])
@api_login_required
def update_document(doc_id):
    """Update a document's title, category, and notes"""
    data = request.json
    db = get_db()
    db.execute(
        'UPDATE documents SET title=?, category=?, notes=? WHERE id=?',
        (data['title'], data['category'], data.get('notes', ''), doc_id)
    )
    db.commit()
    db.close()
    return jsonify({'success': True})


@bp.route('/api/documents/<int:doc_id>', methods=['DELETE'])
@api_login_required
def delete_document(doc_id):
    """Delete a document and its file"""
    db = get_db()
    doc = db.execute('SELECT file_path FROM documents WHERE id = ?', (doc_id,)).fetchone()
    db.execute('DELETE FROM documents WHERE id = ?', (doc_id,))
    db.commit()
    db.close()
    if doc:
        remove_upload(doc['file_path'])
    return jsonify({'success': True})
