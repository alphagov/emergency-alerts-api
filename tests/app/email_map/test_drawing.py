import math
from io import BytesIO

import pytest
from PIL import Image

from app.email_map import map_jpeg
from app.email_map.drawing import (
    FINEST_GROUND,
    OUT_MAX,
    OUT_MIN,
    RED,
    coslat_of,
    draw_credit,
    keep_inside,
    place_names,
    render,
    res,
    scale_and_size,
    zoom_for,
)
from app.email_map.map_data import LOOKS
from tests.app.email_map.conftest import (
    BUCKET,
    LAND,
    LONDON,
    LONDON_LEFT_Z12,
    LONDON_WM,
    TILE_COLOUR,
)

CITY, PLACE = LOOKS["city"], LOOKS["place"]


def picture(jpeg):
    return Image.open(BytesIO(jpeg)).convert("RGB")


def near(colour, want, by=6):
    return all(abs(a - b) <= by for a, b in zip(colour, want, strict=True))


def square(lon, lat, side=0.001):
    return f"({lon} {lat}, {lon + side} {lat}, {lon + side} {lat + side}, {lon} {lat + side}, {lon} {lat})"


def test_draws_the_area_in_red_on_the_map(map_bucket):
    map_bucket.release(ranges={12: LONDON_LEFT_Z12}, names={12: [["Westminster", *LONDON_WM, 5]]})
    jpeg, info = map_jpeg(LONDON, BUCKET)

    img = picture(jpeg)
    assert img.size == (600, 600)
    alpha = 110 / 255  # the areas' fill, over the map
    assert near(img.getpixel((300, 300)), [round(m * (1 - alpha) + r * alpha) for m, r in zip(TILE_COLOUR, RED)])
    assert near(img.getpixel((40, 150)), TILE_COLOUR)  # a tile
    assert near(img.getpixel((560, 150)), LAND)  # outside the range: land
    assert info["zoom"] == 12
    assert info["picture"] == "600x600"
    assert info["tiles_fetched"] == 8  # the left half: the rest is land, not fetched
    assert info["names"] == 1
    assert info["close_ups"] == 0


def test_a_missing_tile_means_no_map(map_bucket):
    map_bucket.release(ranges={12: LONDON_LEFT_Z12})
    map_bucket.s3.delete_object(Bucket=BUCKET, Key="email-map/test/tiles/12/2045/1361.png")
    with pytest.raises(Exception):  # noqa: B017 (botocore's ClientError, by way of the thread pool)
        map_jpeg(LONDON, BUCKET)


def test_small_areas_far_apart_get_numbered_close_ups(map_bucket):
    map_bucket.release()  # no tiles: all land
    two = f"MULTIPOLYGON (({square(-0.1, 51.5)}), ({square(-0.8, 51.5)}))"  # Westminster and Reading
    jpeg, info = render(two, map_bucket.data().release())
    img = picture(jpeg)
    assert info["close_ups"] == 2
    assert img.width > img.height  # the close-ups beside the overview
    assert info["tiles_fetched"] == 0


def test_one_small_area_gets_a_ring_but_no_close_up(map_bucket):
    map_bucket.release()
    jpeg, info = render(f"POLYGON ({square(-0.1, 51.5, 0.0002)})", map_bucket.data().release())
    img = picture(jpeg)
    assert img.size == (600, 600)
    assert info["close_ups"] == 0
    # The ring's red, 40 px (its smallest radius) from the middle
    assert any(near(img.getpixel((300 + dx, 300)), RED, 40) for dx in range(36, 45))


def test_draw_credit_goes_bottom_right():
    img = Image.new("RGBA", (600, 400), (0, 0, 255, 255))
    draw_credit(img, 2026)
    assert img.getpixel((597, 397)) == (255, 255, 255, 255)
    assert img.getpixel((300, 200)) == (0, 0, 255, 255)
    assert img.getpixel((2, 397)) == (0, 0, 255, 255)


def test_scale_and_size():
    lat_51_5 = 6711113  # Web Mercator y
    finest = FINEST_GROUND / coslat_of(lat_51_5 + 50)  # at the area's middle
    # A small area: as detailed as allowed, the smallest picture
    assert scale_and_size((0, lat_51_5, 100, lat_51_5 + 100), 2.0, OUT_MIN, OUT_MAX) == (finest, OUT_MIN)
    # A big one: a bigger picture before less detail
    r, size = scale_and_size((0, lat_51_5, 400000, lat_51_5 + 200000), 2.0, OUT_MIN, OUT_MAX)
    assert size == OUT_MAX and r == 800000 / OUT_MAX
    # Close-ups are the size asked for
    assert scale_and_size((0, lat_51_5, 100, lat_51_5 + 100), 2.0, 296, 296)[1] == 296


@pytest.mark.parametrize(
    "r, zoom",
    [
        (res(12), 12),  # tiles at their own size
        (res(12) * 1.5, 12),  # zoom 12 shrunk, as zoom 11 would be enlarged
        (res(9) * 1.01, 9),
        (res(9) * 0.99, 10),
        (res(2), 6),  # no zoom that coarse: the coarsest there is
        (res(14), 12),  # nor that fine
    ],
)
def test_zoom_for(r, zoom):
    assert zoom_for(r, range(6, 13)) == zoom


@pytest.mark.parametrize(
    "centre, data, areas, want",
    [
        (500, (0, 1000), (480, 520), 500),  # inside the data: left alone
        (20, (0, 1000), (10, 30), 50),  # past the data's edge: moved back inside
        (990, (0, 1000), (980, 999), 950),
        (20, (0, 60), (10, 30), 30),  # the data's narrower than the view: centred on it
        (20, (0, 1000), (-40, 30), 10),  # moved back, but never so far the areas leave the view
    ],
)
def test_keep_inside(centre, data, areas, want):
    assert keep_inside(centre, 50, *data, *areas) == want


def blank(w=600, h=300):
    return Image.new("RGBA", (w, h), (255, 255, 255, 255)), Image.new("L", (w, h), 0)


def at(x, y):
    """Names placed by px: the picture's px are their own Web Mercator."""
    return x, y


def test_place_names_draws_them_in_order_and_leaves_out_ones_that_overlap():
    img, blocked = blank()
    cands = [("Bigtown", 300, 150, CITY), ("Smallville", 320, 152, PLACE), ("Faraway", 100, 50, PLACE)]
    assert place_names(img, cands, at, blocked) == ["Bigtown", "Faraway"]


def test_place_names_leaves_out_names_that_run_off_the_edge_or_touch_what_is_blocked():
    img, blocked = blank()
    blocked.paste(255, (380, 100, 420, 200))  # a ring, say
    cands = [("Edgeton", 5, 150, PLACE), ("Ringford", 400, 150, PLACE), ("Middle", 200, 150, PLACE)]
    assert place_names(img, cands, at, blocked) == ["Middle"]


def test_place_names_doesnt_repeat_a_name_close_by():
    img, blocked = blank(800)
    cands = [("Newport", 100, 150, CITY), ("Newport", 200, 150, PLACE), ("Newport", 500, 150, PLACE)]
    assert place_names(img, cands, at, blocked) == ["Newport", "Newport"]


def test_place_names_puts_the_place_inside_a_small_area_first_just_below_it():
    img, blocked = blank()
    cands = [("Bigtown", 300, 180, CITY), ("Grangemouth", 300, 100, PLACE)]
    below = [(lambda x, y: math.hypot(x - 300, y - 100) < 30, 300, 172)]  # an area round Grangemouth
    assert place_names(img, cands, at, blocked, below) == ["Grangemouth"]
    # Drawn below the area, where Bigtown would have gone, not at its place
    assert img.crop((250, 85, 350, 115)).getcolors() == [(100 * 30, (255, 255, 255, 255))]
    assert len(img.crop((250, 172, 350, 190)).getcolors()) > 1
