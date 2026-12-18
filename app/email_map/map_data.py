"""Reading the email map's data from S3: map tiles and place names, built twice a year by
emergency-alerts-tooling's python-utils/email-map-build (its README describes the files).

The map bucket holds one folder per release, and a pointer naming the one in use:

    email-map/current.json                 {"release": "2026-12"}
    email-map/<release>/manifest.json      what was built: zooms, coverage, tile ranges...
    email-map/<release>/tiles/<z>/<x>/<y>.png
    email-map/<release>/names/<z>.json     each zoom's place names, most important first

A new release goes live by uploading its folder, then changing current.json. The pointer
is read again every POINTER_TTL seconds, so every API process moves to the new release
within that time. Keep the old release's folder until then.

The API may read the bucket but not list it, so a tile that isn't there fails as "access
denied", which can't be told apart from a fault. So the build makes every tile in a
rectangle at each zoom, and the manifest gives each zoom's rectangle: a tile inside it is
fetched, and a failure is an error; a tile outside it is plain land, and isn't fetched.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import boto3
from botocore.config import Config
from PIL import Image

POINTER = "email-map/current.json"
POINTER_TTL = 600  # seconds between reads of the pointer
FETCH_THREADS = 16  # tiles fetched at once
TILE = 256  # px

INK, GREY = (40, 40, 40), (85, 85, 85)

# How each kind of name in a names list looks (the item keys are the build's). Names are
# placed in the list's order, and "space" is the room kept round each, so a name is left
# out if another name already drawn is closer than that.
LOOKS = {
    "city": {"font": ("Bold", 21), "colour": INK, "space": 12},  # capitals and cities
    "town_far": {"font": ("Semibold", 17), "colour": INK, "space": 18},  # towns, zooms 6-10
    "known": {"font": ("Semibold", 17), "colour": INK, "space": 14},  # well-known places
    "town": {"font": ("Semibold", 17), "colour": INK, "space": 14},  # towns, zooms 11-12
    "listed": {"font": ("Regular", 15), "colour": GREY, "space": 16},  # other places the 1:250 000 names
    "place": {"font": ("Regular", 15), "colour": GREY, "space": 16},  # suburbs and villages
    "hamlet": {"font": ("Regular", 14), "colour": GREY, "space": 20},
}


class MapData:
    """The map data in one bucket. Thread-safe: one is shared by every request in a process."""

    def __init__(self, bucket, s3=None, clock=time.monotonic):
        self.bucket = bucket
        self._s3 = s3
        self._clock = clock
        self._lock = threading.Lock()
        self._release = None
        self._checked = None

    @property
    def s3(self):
        with self._lock:
            if self._s3 is None:
                # As many connections kept open as tiles fetched at once: with fewer (boto3
                # keeps 10), each fetch over that opens a new connection and throws it away
                self._s3 = boto3.client("s3", config=Config(max_pool_connections=FETCH_THREADS))
            return self._s3

    def get(self, key):
        return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def release(self):
        """The release in use, reading the pointer again if it's older than POINTER_TTL."""
        now = self._clock()
        with self._lock:
            current, checked = self._release, self._checked
        if current is not None and now - checked < POINTER_TTL:
            return current
        name = json.loads(self.get(POINTER))["release"]
        if current is None or current.name != name:
            current = Release(self, name, json.loads(self.get(f"email-map/{name}/manifest.json")))
        with self._lock:
            self._release, self._checked = current, now
        return current


class Release:
    """One release: its manifest, its names lists (read when first needed, then kept), and
    its tiles (fetched for each picture)."""

    def __init__(self, data, name, manifest):
        self.data = data
        self.name = name
        self.prefix = f"email-map/{name}/"
        self.manifest = manifest
        first, last = manifest["zooms"]  # the first and last zoom built
        self.zooms = range(first, last + 1)
        self.coverage = tuple(manifest["coverage"])  # left, bottom, right, top: Web Mercator metres
        self.land = tuple(manifest["land"])
        self.ranges = {int(z): (t["x"], t["y"]) for z, t in manifest["tiles"].items() if t["x"] is not None}
        self._names = {}
        self._lock = threading.Lock()

    def has_tile(self, z, x, y):
        """Whether the release has this tile: every tile in the zoom's range is there."""
        r = self.ranges.get(z)
        return r is not None and r[0][0] <= x <= r[0][1] and r[1][0] <= y <= r[1][1]

    def tile(self, z, x, y):
        """A tile the release has, as an RGB picture (an error if it can't be fetched)."""
        data = self.data.get(f"{self.prefix}tiles/{z}/{x}/{y}.png")
        with Image.open(BytesIO(data)) as im:
            return im.convert("RGB")

    def land_tile(self):
        return Image.new("RGB", (TILE, TILE), self.land)

    def names(self, z):
        """The zoom's names, most important first: [(name, x, y, looks)], x and y in Web
        Mercator metres."""
        with self._lock:
            if z in self._names:
                return self._names[z]
        body = json.loads(self.data.get(f"{self.prefix}names/{z}.json"))
        unknown = set(body["items"]) - set(LOOKS)
        if unknown:
            raise ValueError(f"Names of a kind the API doesn't know how to draw: {sorted(unknown)}")
        looks = [LOOKS[key] for key in body["items"]]
        rows = [(name, x, y, looks[i]) for name, x, y, i in body["names"]]
        with self._lock:
            self._names[z] = rows
        return rows


class Tiles:
    """The tiles for one picture, with the ones already fetched kept, as the same tiles are
    often needed twice (the overview is drawn again when close-ups go beside it)."""

    def __init__(self, release):
        self.release = release
        self._got = {}
        self.fetched = 0
        self.fetch_seconds = 0.0

    def get_many(self, z, wanted):
        """{(x, y): RGB picture} for the tiles wanted at zoom z, fetching the ones the
        release has (several at once) and using plain land for the rest."""
        todo = [t for t in wanted if (z, *t) not in self._got and self.release.has_tile(z, *t)]
        if todo:
            started = time.perf_counter()
            with ThreadPoolExecutor(min(FETCH_THREADS, len(todo))) as pool:
                pictures = list(pool.map(lambda t: self.release.tile(z, *t), todo))
            self.fetch_seconds += time.perf_counter() - started
            self.fetched += len(todo)
            self._got.update({(z, *t): p for t, p in zip(todo, pictures, strict=True)})
        land = None
        out = {}
        for t in wanted:
            if (z, *t) in self._got:
                out[t] = self._got[(z, *t)]
            else:
                if land is None:
                    land = self.release.land_tile()
                out[t] = land
        return out
