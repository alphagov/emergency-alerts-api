"""Drawing the alert summary email's map (areas.jpg): the alert areas on an OS Open
Zoomstack map, with place names. The design the team approved in December 2026:

  - the areas in red with a white edge, holes left open;
  - the picture is 600-1200 px. One area, or areas close together, fill about half of it;
    areas in separate places fill more of it (MARGIN_GROUPS). It's never more detailed
    than 25 ground metres a pixel, and tiles are shrunk by at most half, never enlarged;
  - a red ring round any group of areas too small to see (smaller in area than a square
    RING_BELOW px across);
  - for 2 to MAX_INSETS separate groups, at least one of them ringed: a close-up of each
    group beside the overview, numbered north to south, all in one picture;
  - the view is kept inside the map's data, never so far that an area leaves it, and
    cropped to the data where it's wider or taller than the data;
  - place names drawn on top, most important first, each at its place or left out (see
    place_names);
  - the OS credit in the bottom right corner.

Distances are in Web Mercator metres (EPSG:3857) unless they're in px.
"""

import math
import threading
from datetime import date
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pyproj import Transformer
from shapely import wkt
from shapely.geometry import MultiPolygon, Point, Polygon
from shapely.ops import transform, unary_union

from app.email_map.map_data import TILE, Tiles

FONTS = Path(__file__).resolve().parent / "fonts"
CREDIT = "Contains OS data © Crown copyright and database right {year}"

ORIGIN = 20037508.342789244  # half the Web Mercator world's width
R0 = 2 * ORIGIN / TILE  # metres a pixel at zoom 0

OUT_MIN, OUT_MAX = 600, 1200  # px: the picture's size, before close-ups go beside it
FINEST_GROUND = 25  # ground metres a pixel: no picture is more detailed than this
MARGIN_ONE, MARGIN_GROUPS = 2.0, 1.3  # field of view / the areas' size, for one group or several
GROUP_GAP = 15000  # ground metres: areas closer than this are one group (one ring, one close-up)
RED = (212, 53, 28)
WHITE = (255, 255, 255)
FILL_ALPHA = 110  # of 255
OUTLINE_PX = 3
EDGE_PX = 1  # white edge either side of the red outline
RING_BELOW = 25  # px: a group smaller in area than a square this size gets a ring
RING_TIMES = 3  # a ring is 3 times as wide as what it circles
RING_MIN_RADIUS = 40  # px
MAX_INSETS = 4  # more groups than this: the overview alone
GAP = 8  # px between the overview and the close-ups
BADGE_RADIUS = 15  # px: the numbered discs
CLEAR = 4  # px kept clear between a name and a ring, a badge or the credit
NAME_ROOM = 150  # px: a place inside an area smaller than this across is named below it
SAME_NAME_PX = 250  # the same name isn't drawn twice this close together
HALO_PX = 2  # white edge round names


def res(z):
    """Web Mercator metres a pixel at zoom z."""
    return R0 / 2**z


def coslat_of(wm_y):
    """cos(latitude) at a Web Mercator y: ground metres = Web Mercator metres x this."""
    return math.cos(math.atan(math.sinh(wm_y / 6378137.0)))


def to_global_px(x, y, z):
    r = res(z)
    return (x + ORIGIN) / r, (ORIGIN - y) / r


def scale_and_size(bounds, margin, out_min, out_max):
    """(metres a pixel, picture size in px) so the areas fill 1 / margin of the picture.
    out_min = out_max: a picture of exactly that size (the close-ups)."""
    minx, miny, maxx, maxy = bounds
    want = margin * max(maxx - minx, maxy - miny, 1.0)
    r, size = max(FINEST_GROUND / coslat_of((miny + maxy) / 2), want / out_min), out_min
    if r > res(11):  # a bigger picture before showing less detail
        size = min(out_max, math.ceil(want / res(11)))
        r = want / size
    if r <= res(11):
        return r, size
    r = max(res(10), want / out_max)
    return r, int(min(out_max, max(out_min, round(want / r))))


def zoom_for(r, zooms):
    """The coarsest tile zoom whose pixels are no bigger than r, within zooms."""
    z = math.ceil(math.log2(R0 / r) - 1e-9)
    return min(max(z, zooms[0]), zooms[-1])


def keep_inside(c, half, lo, hi, amin, amax):
    """A view's centre on one axis (the view is 2 * half wide), moved so the view stays
    within lo..hi, where the map has data, or centred on lo..hi if it's wider than that.
    Never moved so far that the areas (amin..amax) leave it."""
    c = (lo + hi) / 2 if hi - lo <= 2 * half else min(max(c, lo + half), hi - half)
    return min(max(c, amax - half), amin + half)


def crop_to_data(img, to_px, cover, bounds, half):
    """Where the view (2 * half wide) is wider or taller than the data, keep_inside has
    centred it on the data, leaving blank strips both sides: cut them off, but never into
    the areas (bounds). Returns the picture and a to_px for it."""
    W, H = img.size
    (dl, dt), (dr, db) = to_px(cover[0], cover[3]), to_px(cover[2], cover[1])
    (al, at), (ar, ab) = to_px(bounds[0], bounds[3]), to_px(bounds[2], bounds[1])
    x0, x1, y0, y1 = 0, W, 0, H
    if cover[2] - cover[0] <= 2 * half:
        x0, x1 = max(0, min(math.ceil(dl), math.floor(al))), min(W, max(math.floor(dr), math.ceil(ar)))
    if cover[3] - cover[1] <= 2 * half:
        y0, y1 = max(0, min(math.ceil(dt), math.floor(at))), min(H, max(math.floor(db), math.ceil(ab)))
    if (x0, y0, x1, y1) == (0, 0, W, H):
        return img, to_px

    def cropped(x, y):
        px, py = to_px(x, y)
        return px - x0, py - y0

    return img.crop((x0, y0, x1, y1)), cropped


def base_map(tiles, z, centre, r, size):
    """The map, size x size px at r metres a pixel round centre, from zoom z's tiles:
    (RGBA picture, a Web Mercator -> px function)."""
    half = size * r / res(z) / 2
    gcx, gcy = to_global_px(*centre, z)
    gx0, gy0, gx1, gy1 = gcx - half, gcy - half, gcx + half, gcy + half
    tx0, ty0, tx1, ty1 = (math.floor(v / TILE) for v in (gx0, gy0, gx1, gy1))
    wanted = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
    got = tiles.get_many(z, wanted)
    canvas = Image.new("RGB", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE), WHITE)
    for tx, ty in wanted:
        canvas.paste(got[(tx, ty)], ((tx - tx0) * TILE, (ty - ty0) * TILE))
    ox, oy = tx0 * TILE, ty0 * TILE
    img = canvas.resize((size, size), Image.Resampling.LANCZOS, box=(gx0 - ox, gy0 - oy, gx1 - ox, gy1 - oy))
    k = size / (gx1 - gx0)

    def to_px(x, y):
        gx, gy = to_global_px(x, y, z)
        return (gx - gx0) * k, (gy - gy0) * k

    return img.convert("RGBA"), to_px


def draw_areas(img, polys, to_px):
    """Red fill with holes left open, then a red outline on every ring with a white edge."""
    mask = Image.new("L", img.size, 0)
    md = ImageDraw.Draw(mask)
    for poly in polys:
        md.polygon([to_px(x, y) for x, y in poly.exterior.coords], fill=255)
        for ring in poly.interiors:
            md.polygon([to_px(x, y) for x, y in ring.coords], fill=0)
    overlay = Image.new("RGBA", img.size, RED + (0,))
    overlay.putalpha(mask.point(lambda v: v * FILL_ALPHA // 255))
    img = Image.alpha_composite(img, overlay)
    d = ImageDraw.Draw(img)
    rings = [[to_px(x, y) for x, y in ring.coords] for poly in polys for ring in [poly.exterior, *poly.interiors]]
    for colour, w in ((WHITE, OUTLINE_PX + 2 * EDGE_PX), (RED, OUTLINE_PX)):
        for pts in rings:
            d.line(pts, fill=colour, width=w, joint="curve")
    return img


def groups_of(polys):
    """The areas in groups: areas less than GROUP_GAP apart on the ground are one group.
    Web Mercator stretches distances by 1 / cos(latitude), so each area's half-gap is
    stretched by as much at its own latitude."""
    blobs = unary_union([p.buffer(GROUP_GAP / 2 / coslat_of(p.centroid.y)) for p in polys])
    blobs = list(blobs.geoms) if hasattr(blobs, "geoms") else [blobs]
    return [MultiPolygon([p for p in polys if p.intersects(b)]) for b in blobs]


def ring_place(group, to_px):
    """(centre x, centre y, radius) of the ring round a group."""
    minx, miny, maxx, maxy = group.bounds
    (x0, y1), (x1, y0) = to_px(minx, miny), to_px(maxx, maxy)
    half = max(x1 - x0, y1 - y0) / 2
    return (x0 + x1) / 2, (y0 + y1) / 2, max(RING_MIN_RADIUS, half * RING_TIMES)


def draw_ring(img, group, to_px):
    """A red ring with a white halo round a group."""
    cx, cy, rad = ring_place(group, to_px)
    d = ImageDraw.Draw(img)
    d.ellipse((cx - rad - 3, cy - rad - 3, cx + rad + 3, cy + rad + 3), outline=WHITE, width=10)
    d.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), outline=RED, width=4)


def badge_place(group, ringed, to_px):
    """Where a group's number goes on the overview: on its ring, top right, or beside the
    group's top right corner if it has no ring."""
    if ringed:
        cx, cy, rad = ring_place(group, to_px)
        return cx + rad * math.cos(math.radians(45)), cy - rad * math.sin(math.radians(45))
    (bx, _), (_, by) = to_px(group.bounds[2], 0), to_px(0, group.bounds[3])
    return bx + BADGE_RADIUS, by - BADGE_RADIUS


def badge(img, x, y, n):
    """A numbered red disc with a white edge, centred on x, y."""
    d = ImageDraw.Draw(img)
    rad = BADGE_RADIUS
    d.ellipse((x - rad, y - rad, x + rad, y + rad), fill=RED, outline=WHITE, width=2)
    d.text((x, y), str(n), fill=WHITE, font=ImageFont.load_default(size=18), anchor="mm")


def credit_box(draw, year):
    """(left, top, right, bottom) of the credit's text, at the origin."""
    return draw.textbbox((0, 0), CREDIT.format(year=year), font=ImageFont.load_default(size=12))


def draw_credit(img, year):
    d = ImageDraw.Draw(img)
    l, t, r, b = credit_box(d, year)
    x, y = img.width - (r - l) - 8, img.height - (b - t) - 8
    d.rectangle((x - 4, y - 3, img.width, img.height), fill=WHITE + (255,))
    d.text((x - l, y - t), CREDIT.format(year=year), fill=(40, 40, 40, 255), font=ImageFont.load_default(size=12))


def blocked_mask(size, groups, ringed, to_px, badges, corner_badge, year):
    """Where names may not go: each ring and everything inside it, the numbered badges
    (badges: whether this map gets them; corner_badge: a close-up's), and the credit."""
    w, h = size
    m = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(m)
    disc = BADGE_RADIUS + CLEAR
    for i, g in enumerate(groups):
        if i in ringed:
            cx, cy, rad = ring_place(g, to_px)
            out = rad + 3 + CLEAR  # the ring's white halo reaches 3 px outside it
            d.ellipse((cx - out, cy - out, cx + out, cy + out), fill=255)
        if badges:
            bx, by = badge_place(g, i in ringed, to_px)
            d.ellipse((bx - disc, by - disc, bx + disc, by + disc), fill=255)
    if corner_badge:
        c = BADGE_RADIUS + 8
        d.ellipse((c - disc, c - disc, c + disc, c + disc), fill=255)
    l, t, r, b = credit_box(d, year)
    d.rectangle((w - (r - l) - 8 - 4 - CLEAR, h - (b - t) - 8 - 3 - CLEAR, w, h), fill=255)
    return m


def name_below(groups, ringed, to_px):
    """For place_names: each ring, and each area under NAME_ROOM px across, with where a
    name from inside it goes, (inside(x, y), middle, top): centred just below it."""
    out = []
    for i, g in enumerate(groups):
        if i in ringed:
            cx, cy, rad = ring_place(g, to_px)
            clear = rad + 3 + CLEAR

            def inside(wx, wy, cx=cx, cy=cy, clear=clear):
                x, y = to_px(wx, wy)
                return math.hypot(x - cx, y - cy) < clear

            out.append((inside, cx, cy + clear + 2))
            continue
        (x0, y1), (x1, y0) = to_px(g.bounds[0], g.bounds[1]), to_px(g.bounds[2], g.bounds[3])
        if max(x1 - x0, y1 - y0) < NAME_ROOM:
            out.append((lambda wx, wy, g=g: g.contains(Point(wx, wy)), (x0 + x1) / 2, y1 + 2 + EDGE_PX + CLEAR + 2))
    return out


_fonts = threading.local()  # each thread its own, as a font may not be safe to share


def font(weight, px):
    got = _fonts.__dict__.setdefault("got", {})
    if (weight, px) not in got:
        got[(weight, px)] = ImageFont.truetype(str(FONTS / f"SourceSansPro-{weight}.ttf"), px)
    return got[(weight, px)]


def same_name(name):
    return " ".join(name.lower().replace("'", "").replace(".", "").replace("-", " ").split())


def place_names(img, cands, to_px, blocked, below=()):
    """Draw names on a finished picture, in the order given (most important first): each
    at its place, or left out if it would overlap a name already drawn (with its looks'
    space round each), touch `blocked` (an L mask), run off the edge, or repeat a name
    drawn within SAME_NAME_PX. Names may touch the alert's outline.

    A name whose place is inside a ring, or inside an area too small to hold a name, goes
    just below it, before all other names, as it's the place the alert is in. below:
    (inside(x, y), middle, top) for each such ring or area. Returns the names drawn."""
    d = ImageDraw.Draw(img)
    W, H = img.size
    spots = []
    for name, wx, wy, looks in cands:
        x, y = to_px(wx, wy)
        under = next(((bx, top) for inside, bx, top in below if inside(wx, wy)), None)
        spots.append((under is None, name, x, y, looks, under))
    spots.sort(key=lambda sp: sp[0])  # names going below an area first, otherwise in the order given
    boxes, seen, names = [], {}, []
    for _, name, x, y, looks, under in spots:
        if any(math.hypot(x - a, y - b) < SAME_NAME_PX for a, b in seen.get(same_name(name), [])):
            continue
        f = font(*looks["font"])
        tx, ty = x, y
        if under:
            tx, ty = under[0], under[1] - d.textbbox((0, 0), name, font=f, anchor="mm", stroke_width=HALO_PX)[1]
        l, t, r, b = d.textbbox((tx, ty), name, font=f, anchor="mm", stroke_width=HALO_PX)
        if l < 2 or t < 2 or r > W - 2 or b > H - 2:
            continue
        pad = looks["space"]
        box = (l - pad, t - pad, r + pad, b + pad)
        if any(box[0] < o[2] and o[0] < box[2] and box[1] < o[3] and o[1] < box[3] for o in boxes):
            continue
        if blocked.crop((int(l), int(t), math.ceil(r), math.ceil(b))).getbbox():
            continue
        boxes.append(box)
        seen.setdefault(same_name(name), []).append((x, y))
        names.append(name)
        d.text(
            (tx, ty),
            name,
            font=f,
            anchor="mm",
            fill=looks["colour"],
            stroke_width=HALO_PX,
            stroke_fill=WHITE,
        )
    return names


def one_map(polys, groups, bounds, tiles, year, out_min=OUT_MIN, out_max=OUT_MAX, badges=False, corner_badge=False):
    """One map of all the areas, framed on `groups`, with rings and names:
    (RGBA picture, to_px, {group index: ringed}, info)."""
    release = tiles.release
    r, size = scale_and_size(bounds, MARGIN_ONE if len(groups) == 1 else MARGIN_GROUPS, out_min, out_max)
    z = zoom_for(r, release.zooms)
    minx, miny, maxx, maxy = bounds
    half = size * r / 2
    cover = release.coverage
    cx = keep_inside((minx + maxx) / 2, half, cover[0], cover[2], minx, maxx)
    cy = keep_inside((miny + maxy) / 2, half, cover[1], cover[3], miny, maxy)
    img, to_px = base_map(tiles, z, (cx, cy), r, size)
    img, to_px = crop_to_data(img, to_px, cover, bounds, half)
    img = draw_areas(img, polys, to_px)
    ringed = set()
    for i, g in enumerate(groups):
        if math.sqrt(g.area) / r < RING_BELOW:  # the side of a square of the same area, px
            draw_ring(img, g, to_px)
            ringed.add(i)
    x0, y0, x1, y1 = cx - half, cy - half, cx + half, cy + half
    cands = [c for c in release.names(z) if x0 <= c[1] <= x1 and y0 <= c[2] <= y1]
    mask = blocked_mask(img.size, groups, ringed, to_px, badges, corner_badge, year)
    names = place_names(img, cands, to_px, mask, name_below(groups, ringed, to_px))
    return img, to_px, ringed, {"zoom": z, "names": len(names)}


def render(wkt_text, release, year=None):
    """The map for an alert, whose areas are WKT in longitude and latitude, drawn from a
    release (map_data.Release): (JPEG bytes, info about the picture)."""
    year = year or date.today().year
    to_wm = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    geom = transform(to_wm.transform, wkt.loads(wkt_text))
    polys = [geom] if isinstance(geom, Polygon) else list(geom.geoms)
    groups = sorted(groups_of(polys), key=lambda g: -g.centroid.y)  # numbered north to south
    tiles = Tiles(release)
    img, to_px, ringed, info = one_map(polys, groups, geom.bounds, tiles, year)
    insets = 2 <= len(groups) <= MAX_INSETS and bool(ringed)
    if insets:
        # The overview again, with room kept for the numbers, which only it knows it needs now
        over, to_px, ringed, info = one_map(polys, groups, geom.bounds, tiles, year, badges=True)
        side = (over.height - GAP) // 2  # two close-ups to a column, as tall as the overview
        cols = math.ceil(len(groups) / 2)
        img = Image.new("RGBA", (over.width + cols * (side + GAP), over.height), WHITE + (255,))
        img.paste(over, (0, 0))
        for i, g in enumerate(groups):
            badge(img, *badge_place(g, i in ringed, to_px), i + 1)
            close, _, _, close_info = one_map(polys, [g], g.bounds, tiles, year, side, side, corner_badge=True)
            x, y = over.width + GAP + i // 2 * (side + GAP), i % 2 * (side + GAP)
            img.paste(close, (x, y))
            badge(img, x + BADGE_RADIUS + 8, y + BADGE_RADIUS + 8, i + 1)
            info["names"] += close_info["names"]
    draw_credit(img, year)
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=75, optimize=True, subsampling=0)
    info.update(
        {
            "release": release.name,
            "picture": f"{img.width}x{img.height}",
            "close_ups": len(groups) if insets else 0,
            "tiles_fetched": tiles.fetched,
            "fetch_seconds": round(tiles.fetch_seconds, 3),
            "kb": round(len(buf.getvalue()) / 1024),
        }
    )
    return buf.getvalue(), info
