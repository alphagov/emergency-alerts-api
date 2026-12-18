import pytest
from botocore.exceptions import ClientError

from app.email_map.map_data import (
    FETCH_THREADS,
    LOOKS,
    POINTER_TTL,
    MapData,
    Tiles,
)
from tests.app.email_map.conftest import LAND, TILE_COLOUR


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_the_release_in_use_is_the_one_the_pointer_names(map_bucket):
    map_bucket.release("2026-06", current=False)
    map_bucket.release("2026-12", ranges={12: ((10, 11), (20, 22))})
    release = map_bucket.data().release()
    assert release.name == "2026-12"
    assert list(release.zooms) == [6, 7, 8, 9, 10, 11, 12]
    assert release.ranges == {12: ([10, 11], [20, 22])}


def test_the_pointer_is_read_again_after_a_while(map_bucket, mocker):
    clock = Clock()
    map_bucket.release("2026-06")
    data = map_bucket.data(clock=clock)
    first = data.release()
    get = mocker.spy(data, "get")

    map_bucket.release("2026-12")  # goes live
    clock.now += POINTER_TTL - 1
    assert data.release() is first
    assert get.call_count == 0

    clock.now += 1
    assert data.release().name == "2026-12"
    assert [c.args[0] for c in get.call_args_list] == ["email-map/current.json", "email-map/2026-12/manifest.json"]


def test_an_unchanged_pointer_keeps_the_release_already_read(map_bucket, mocker):
    clock = Clock()
    map_bucket.release("2026-12")
    data = map_bucket.data(clock=clock)
    first = data.release()
    get = mocker.spy(data, "get")
    clock.now += POINTER_TTL
    assert data.release() is first
    assert [c.args[0] for c in get.call_args_list] == ["email-map/current.json"]


def test_tiles_outside_the_range_are_land_and_not_fetched(map_bucket):
    map_bucket.release(ranges={12: ((10, 11), (20, 20))})
    tiles = Tiles(map_bucket.data().release())
    got = tiles.get_many(12, [(10, 20), (11, 20), (12, 20), (10, 19)])
    assert got[(10, 20)].getpixel((5, 5)) == TILE_COLOUR
    assert got[(11, 20)].getpixel((5, 5)) == TILE_COLOUR
    assert got[(12, 20)].getpixel((5, 5)) == LAND
    assert got[(10, 19)].getpixel((5, 5)) == LAND
    assert got[(10, 20)].size == got[(12, 20)].size == (256, 256)
    assert tiles.fetched == 2
    assert all(t.getpixel((5, 5)) == LAND for t in tiles.get_many(11, [(5, 10)]).values())
    assert tiles.fetched == 2


def test_tiles_already_fetched_for_a_picture_are_not_fetched_again(map_bucket):
    map_bucket.release(ranges={12: ((10, 11), (20, 20))})
    tiles = Tiles(map_bucket.data().release())
    tiles.get_many(12, [(10, 20)])
    tiles.get_many(12, [(10, 20), (11, 20)])
    assert tiles.fetched == 2


def test_a_missing_tile_inside_the_range_is_an_error(map_bucket):
    map_bucket.release(ranges={12: ((10, 11), (20, 20))})
    map_bucket.s3.delete_object(Bucket="test-map-bucket", Key="email-map/test/tiles/12/11/20.png")
    with pytest.raises(ClientError):
        Tiles(map_bucket.data().release()).get_many(12, [(10, 20), (11, 20)])


def test_names_keep_their_order_and_get_their_looks(map_bucket):
    map_bucket.release(names={9: [["York", 1, 2, 0], ["Acomb", 3, 4, 5], ["Selby", 5, 6, 1]]})
    release = map_bucket.data().release()
    assert release.names(9) == [
        ("York", 1, 2, LOOKS["city"]),
        ("Acomb", 3, 4, LOOKS["place"]),
        ("Selby", 5, 6, LOOKS["town_far"]),
    ]
    assert release.names(12) == []


def test_names_of_a_kind_the_api_cant_draw_are_an_error(map_bucket):
    map_bucket.release(items=["city", "castle"], names={9: [["York", 1, 2, 0]]})
    with pytest.raises(ValueError, match="castle"):
        map_bucket.data().release().names(9)


def test_the_s3_client_keeps_a_connection_open_for_each_tile_fetched_at_once(map_bucket):
    assert MapData("test-map-bucket").s3.meta.config.max_pool_connections == FETCH_THREADS
