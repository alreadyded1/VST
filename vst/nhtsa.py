"""NHTSA VIN decode / recall lookup helpers."""

import json
from urllib.parse import quote

import requests
from flask import jsonify

from vst.extensions import ApiError


NHTSA_HEADERS = {
    'User-Agent': 'VST-Vehicle-Tracker/1.0',
    'Accept': 'application/json'
}


def fetch_recalls_list(params):
    """Recalls from NHTSA for a VIN or a make, model and year, as a list.
    Raises ApiError when the service can't be reached or answers oddly."""
    try:
        # params= URL-encodes values, so makes/models with spaces or '&' work
        response = requests.get('https://api.nhtsa.gov/recalls/recallsByVehicle',
                                params=params, headers=NHTSA_HEADERS, timeout=10)
    except requests.exceptions.Timeout:
        raise ApiError('NHTSA took too long to answer. Please try again.', 504)
    except requests.exceptions.RequestException as e:
        print(f'Recall check failed: {e}')
        raise ApiError('Could not reach NHTSA to check recalls. Check that this server can reach the '
                       'internet, then try again.', 502)

    # NHTSA API quirk: returns 400 even for successful queries with no results
    if response.status_code not in (200, 400):
        error_msg = f'NHTSA Recalls API returned status {response.status_code}'
        if response.text:
            error_msg += f': {response.text[:100]}'
        raise ApiError(error_msg, 502)
    try:
        data = response.json()
    except ValueError:
        raise ApiError('Invalid JSON response from NHTSA', 502)
    if 'results' not in data and 'Results' not in data:
        raise ApiError('Invalid response format from NHTSA', 502)

    # Handle both lowercase and uppercase keys
    results = data.get('results') or data.get('Results') or []
    return [{
        'nhtsa_campaign_number': recall.get('NHTSACampaignNumber', ''),
        'manufacturer': recall.get('Manufacturer', ''),
        'subject': recall.get('Subject', ''),
        'summary': recall.get('Summary', ''),
        'consequence': recall.get('Consequence', ''),
        'remedy': recall.get('Remedy', ''),
        'report_date': recall.get('ReportReceivedDate', ''),
        'component': recall.get('Component', '')
    } for recall in results]


def _fetch_recalls(params):
    """Query the NHTSA recalls API and return a JSON response for the client"""
    recalls = fetch_recalls_list(params)
    return jsonify({'success': True, 'count': len(recalls), 'recalls': recalls})


def recall_status(db, vehicle):
    """What the last recall check found: campaigns, and how many are still
    open (no completed "Recall Repair" reminder for them)"""
    try:
        campaigns = json.loads(vehicle['recall_campaigns'] or '[]')
    except ValueError:
        campaigns = []
    done = {r['service_type'] for r in db.execute(
        "SELECT service_type FROM service_reminders WHERE vehicle_id = ? AND completed = 1 "
        "AND service_type LIKE 'Recall Repair: %'", (vehicle['id'],)).fetchall()}
    open_count = sum(1 for c in campaigns if f'Recall Repair: {c}' not in done)
    return {'checked_at': vehicle['recalls_checked_at'], 'total': len(campaigns),
            'open': open_count if vehicle['recalls_checked_at'] else None}
