import json
from io import BytesIO

import boto3
import pytest
from PIL import Image

from app.email_map import forget_map_data
from app.email_map.map_data import MapData

BUCKET = "test-map-bucket"
ITEMS = ["city", "town_far", "known", "town", "listed", "place", "hamlet"]
LAND = (250, 250, 247)
TILE_COLOUR = (205, 224, 240)  # every tile made up here is this colour
# Roughly Great Britain's, in Web Mercator metres: no test's view is moved to stay inside it
COVERAGE = [-1400000, 6300000, 500000, 8800000]
LONDON = "POLYGON ((-0.1400 51.5150,-0.1400 51.4950,-0.1000 51.4950,-0.1000 51.5150,-0.1400 51.5150))"
LONDON_WM = (-13358, 6711113)  # the middle of LONDON
# The zoom 12 tiles under the left half of a picture of LONDON: the rest of it is outside
# the range, so land (from 388 px across)
LONDON_LEFT_Z12 = ((2045, 2046), (1360, 1363))


def png(colour):
    buf = BytesIO()
    Image.new("RGB", (256, 256), colour).save(buf, format="PNG")
    return buf.getvalue()


class Bucket:
    """A map bucket in moto's S3, to put made-up releases in."""

    def __init__(self):
        self.s3 = boto3.client("s3")
        self.s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})

    def put(self, key, body):
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=body)

    def release(self, name="test", ranges=None, names=None, items=ITEMS, current=True):
        """A release at zooms 6-12. ranges: {zoom: ((x0, x1), (y0, y1))}, the tiles made
        (all TILE_COLOUR); every other zoom has none. names: {zoom: [[name, x, y, item]]}."""
        ranges, names = ranges or {}, names or {}
        tiles = {}
        for z in range(6, 13):
            if z in ranges:
                (x0, x1), (y0, y1) = ranges[z]
                for x in range(x0, x1 + 1):
                    for y in range(y0, y1 + 1):
                        self.put(f"email-map/{name}/tiles/{z}/{x}/{y}.png", png(TILE_COLOUR))
                tiles[str(z)] = {"count": 1, "bytes": 1, "x": [x0, x1], "y": [y0, y1]}
            else:
                tiles[str(z)] = {"count": 0, "bytes": 0, "x": None, "y": None}
            body = {"zoom": z, "items": items, "names": names.get(z, [])}
            self.put(f"email-map/{name}/names/{z}.json", json.dumps(body))
        manifest = {"zooms": [6, 12], "coverage": COVERAGE, "land": list(LAND), "tiles": tiles}
        self.put(f"email-map/{name}/manifest.json", json.dumps(manifest))
        if current:
            self.point_to(name)

    def point_to(self, name):
        self.put("email-map/current.json", json.dumps({"release": name}))

    def data(self, **kwargs):
        return MapData(BUCKET, s3=self.s3, **kwargs)


@pytest.fixture
def map_bucket(mocked_aws):
    forget_map_data()
    yield Bucket()
    forget_map_data()
