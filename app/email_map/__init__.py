"""The map in the alert summary email (areas.jpg): the alert areas drawn on an OS Open
Zoomstack map with place names, from tiles and names lists in the map bucket.

map_data.py reads the bucket; drawing.py draws the picture. The data is built by
emergency-alerts-tooling's python-utils/email-map-build, whose README describes it.
"""

import threading

from app.email_map.drawing import render
from app.email_map.map_data import MapData

_map_data = {}
_lock = threading.Lock()


def map_data(bucket):
    """The MapData for a bucket, shared by every request in this process, so the manifest
    and names lists are read once."""
    with _lock:
        if bucket not in _map_data:
            _map_data[bucket] = MapData(bucket)
        return _map_data[bucket]


def forget_map_data():
    """For tests: read everything afresh."""
    with _lock:
        _map_data.clear()


def map_jpeg(wkt_text, bucket):
    """(JPEG bytes, info) for an alert whose areas are WKT in longitude and latitude."""
    return render(wkt_text, map_data(bucket).release())
