#!/usr/bin/env python
"""Exit non-zero when PROJ moves your data with a null-shift operation.

A pip-installed pyproj ships no datum grids. Ask it to move a layer from one
datum to another and PROJ quietly falls back: either to a "ballpark" offset, or
to a Helmert operation whose translation is zero. Nothing raises. The layer
lands a few feet to a few metres from where it belongs, and every area figure
computed afterwards is quietly wrong.

datumcheck asks PROJ the question the other way round. It transforms real
probe points, asks PROJ which operation it actually used for each one, and
refuses when that operation shifts nothing. With a control file of known-good
coordinates it also reports how far off the result is, in US survey feet and in
acres of a parcel that moved that far.

    python datumcheck.py --self-test
    python datumcheck.py --from EPSG:2237 --to EPSG:2883 --point 500000 1500000
    python datumcheck.py --from EPSG:2237 --to EPSG:2883 --control truth.csv
    python datumcheck.py --from EPSG:2237 --to EPSG:2883 --emit-control pts.csv
    python datumcheck.py --from EPSG:26760 --to EPSG:2238 --arcpy --point 500000 500000

With no --point, --control or --emit-control the probe is the centre of both
areas of use, moved inside the area of the most accurate operation PROJ lists
for the pair. It can still lie offshore. A ballpark offset there exits 2 and
asks for --point. A probe outside the area of use of the source CRS exits 2.

--arcpy asks arcpy instead of PROJ, and needs ArcGIS Pro's Python. A
geometry's projectAs applies no datum shift when the call names no
transformation, and nothing warns. The check projects each point with the
transformation --transform names, or with none, and says how far that lands
from each transformation arcpy lists first.

The check writes no file. --emit-control prints to standard output, so a host
that has the grids can hand the truth to a host that has not. Two things write
outside this tool's control: --self-test puts CSV fixtures in a temporary
directory that it removes, and PROJ itself creates cache.db in its user
directory when PROJ_NETWORK=ON.

Exit codes: 0 no problem found, 1 a null-shift operation was used, 2 the check
could not run, 3 a more accurate operation exists but its grids are missing,
4 the control file missed by more than --max-miss (only with that flag),
64 usage error, 70 a fault in this tool.
"""

from __future__ import print_function

import argparse
import contextlib
import csv
import http.server
import importlib.util
import io
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import types
import warnings

# =============================================================================
# CONFIGURATION. Deliberately not flags. Change here, not at the call site.
# =============================================================================

# Exact by definition: the US survey foot is 1200/3937 of a metre. EPSG records
# the same ratio as the unit conversion factor of every "ftUS" coordinate system.
METRES_PER_FTUS = 1200.0 / 3937.0

# Square feet in an acre. Areas here are in square US survey feet.
SQFT_PER_ACRE = 43560.0

# Parcel size, in acres, used to turn a positional miss into displaced acres.
DEFAULT_PARCEL_ACRES = 1.0

# Half-width in degrees of the box around a probe that PROJ is asked about when
# it lists the operations that need grids. Small, so that an operation which only
# covers another state or country is not reported as missing here.
PROBE_BOX_DEGREES = 0.01

# Oldest pyproj and PROJ the tool accepts. Before PROJ 9.2 the database has no
# NADCON5 operations, so the report said "a grid cannot fix this pair" for
# pairs that a grid does fix, and pyproj 3.4 has no only_best argument.
MIN_PYPROJ = (3, 5)
MIN_PROJ = (9, 2)

# A point that moves less than this many degrees (about 0.1 mm) did not move.
# Used only where the operation holds an optional grid, which PROJ skips
# without a warning when the file is missing.
UNMOVED_DEGREES = 1e-9

# With --arcpy: a point that a transformation moves less than this many feet
# did not move, and how many of the listed transformations are compared.
UNMOVED_FEET = 0.001
ARCPY_COMPARED = 5

# =============================================================================
# End of CONFIGURATION.
# =============================================================================

OK = "OK"
DEGRADED = "DEGRADED"
NULL_SHIFT = "NULL SHIFT"
CONTROL_MISS = "CONTROL MISS"

EXIT_OK = 0
EXIT_NULL = 1
EXIT_ERROR = 2
EXIT_DEGRADED = 3
EXIT_MISS = 4
EXIT_USAGE = 64
EXIT_FAULT = 70

CONTROL_COLUMNS = ("sx", "sy", "tx", "ty")
POINT_COLUMNS = ("sx", "sy")

# Test-only switch of PROJ. PROJ labels it "for testing purposes only"; the
# self-test uses it to hide the grids of the machine it runs on.
ISOLATION_ENV = ("PROJ_USER_WRITABLE_DIRECTORY", "PROJ_NETWORK")


# ----------------------------------------------------------------- pure core

def metres_to_ftus(metres):
    """Convert metres to US survey feet."""
    return metres / METRES_PER_FTUS


def usable_parcel_acres(acres):
    """True for a positive size whose area in square feet is a finite number.

    nan, zero, a negative size and infinity fail. So does a size so large that
    its area overflows to infinity, which would print as nan acres.
    """
    return 0 < acres * SQFT_PER_ACRE < math.inf


def displaced_acres(parcel_acres, dx_ft, dy_ft):
    """Acres of a square parcel that fall outside its true position.

    The parcel is a square of parcel_acres acres. It moved by (dx_ft, dy_ft)
    US survey feet. The part that no longer overlaps the true square is the
    ground that is now claimed wrongly. A move of one side or more displaces
    the whole parcel.
    """
    if not usable_parcel_acres(parcel_acres):
        raise ValueError("the parcel size must be a positive number of acres")
    area = parcel_acres * SQFT_PER_ACRE
    side = math.sqrt(area)
    overlap = max(0.0, side - abs(dx_ft)) * max(0.0, side - abs(dy_ft))
    return (area - overlap) / SQFT_PER_ACRE


def miss_ft(dx_ft, dy_ft):
    """Length of an offset, in US survey feet."""
    return math.hypot(dx_ft, dy_ft)


def summarize_misses(misses, parcel_acres):
    """Worst and mean miss in feet, and the worst displaced acres."""
    lengths = [miss_ft(dx, dy) for dx, dy in misses]
    acres = [displaced_acres(parcel_acres, dx, dy) for dx, dy in misses]
    return {"rows": len(misses), "worst_ft": max(lengths),
            "mean_ft": sum(lengths) / len(lengths),
            "worst_acres": max(acres), "parcel_acres": parcel_acres}


def is_null_grid(value):
    """True when a parameter names only PROJ's built-in "null" grid.

    PROJ ships a grid called "null" that shifts nothing anywhere (see the
    "Geodetic transformation" page). "+nadgrids=null" is a datum step that
    cannot move a point. A list such as "conus,null" is not null: its other
    grids do shift.
    """
    return isinstance(value, str) and all(
        name == "null" for name in value.split(","))


def is_null_step(step, op_accuracy):
    """True when one step of an operation moves nothing.

    A step is a null shift when PROJ synthesised it as a "Ballpark" offset, or
    when it is a transformation whose every parameter is the number zero.
    An operation PROJ states to be exact (accuracy 0) is the same datum seen
    twice, and a zero there is correct, not a fallback. A grid step carries a
    file name, which is a string, so it is never zero, except for PROJ's
    built-in "null" grid.
    """
    if step.get("type") != "Transformation":
        return False
    if str(step.get("name", "")).startswith("Ballpark"):
        return True
    if op_accuracy == 0.0:
        return False
    params = step.get("parameters") or []
    if not params:
        return False
    for param in params:
        value = param.get("value")
        if is_null_grid(value):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if value != 0:
            return False
    return True


def is_null_op(steps, op_accuracy):
    """True when the operation has datum steps and all of them are null."""
    datum = [s for s in steps if s.get("type") == "Transformation"]
    if not datum:
        return False
    return all(is_null_step(s, op_accuracy) for s in datum)


def uses_ballpark(steps):
    """True when any datum step is a PROJ "Ballpark" offset."""
    return any(s.get("type") == "Transformation"
               and str(s.get("name", "")).startswith("Ballpark")
               for s in steps)


def optional_grids(steps):
    """Names of the optional grids ("@name") that the datum steps hold.

    A proj4 string such as +nadgrids=@conus lists grids by file name. PROJ
    treats an "@" name as optional and, when no listed file exists, applies no
    shift and says nothing. The name is a string, so is_null_step cannot see
    that the step does nothing.
    """
    names = []
    for step in steps:
        if step.get("type") != "Transformation":
            continue
        for param in step.get("parameters") or []:
            value = param.get("value")
            if isinstance(value, str):
                names.extend(n for n in value.split(",") if n.startswith("@"))
    return names


def unmoved(x, y, gx, gy):
    """True when a geographic point came out where it went in."""
    return abs(gx - x) < UNMOVED_DEGREES and abs(gy - y) < UNMOVED_DEGREES


def better_missing(used_accuracy, unavailable):
    """The unavailable operations that are more accurate than the one used.

    PROJ reports accuracy -1 when it does not know it. An unknown accuracy is
    never better than a known one, and any known accuracy beats an unknown one.
    """
    out = []
    for op in unavailable:
        acc = op.get("accuracy", -1)
        if acc < 0:
            continue
        if used_accuracy < 0 or acc < used_accuracy:
            out.append(op)
    return out


def judge(null, used_accuracy, unavailable):
    """The verdict for one probe."""
    if null:
        return NULL_SHIFT
    if better_missing(used_accuracy, unavailable):
        return DEGRADED
    return OK


def usable_max_miss(feet):
    """True for a finite miss limit of zero or more."""
    return 0 <= feet < math.inf


def control_gate(code, summary, max_miss_ft):
    """Exit code once the optional control limit is applied. A worse code
    stays; a clean run becomes EXIT_MISS when the worst miss is over the
    limit. With no limit the control result never changes the code."""
    if (code == EXIT_OK and max_miss_ft is not None
            and summary["worst_ft"] > max_miss_ft):
        return EXIT_MISS
    return code


def exit_code(verdicts):
    """Collapse the verdicts of all probes into one exit code."""
    if NULL_SHIFT in verdicts:
        return EXIT_NULL
    if DEGRADED in verdicts:
        return EXIT_DEGRADED
    return EXIT_OK


def finite_pair(a, b):
    """True when both numbers are finite."""
    return math.isfinite(a) and math.isfinite(b)


def check_point(x, y):
    """Return (x, y) when both are finite numbers."""
    if not finite_pair(x, y):
        raise ValueError("a point must be finite, got %r %r" % (x, y))
    return x, y


def parse_rows(text, columns):
    """Parse CSV text into a list of float tuples, one per row.

    The header must name every column in columns. A row that is short, or has a
    value that is not a finite number, names its line in the error.
    """
    reader = csv.DictReader(io.StringIO(text))
    try:
        return _parse_records(reader, columns)
    except csv.Error as exc:
        # A NUL byte (Python before 3.11) or a field over 128 KiB.
        raise ValueError("line %d: %s" % (reader.line_num, exc))


def _parse_records(reader, columns):
    """The body of parse_rows; csv.Error escapes to the caller."""
    fields = reader.fieldnames or []
    missing = [c for c in columns if c not in fields]
    if missing:
        raise ValueError("the header lacks column %s; it has %s" % (
            ", ".join(missing), ", ".join(fields) or "no columns"))
    rows = []
    for record in reader:
        line = reader.line_num
        values = []
        for col in columns:
            cell = record.get(col)
            try:
                value = float(cell)
            except (TypeError, ValueError):
                raise ValueError("line %d: %s is %r, not a number" % (
                    line, col, cell))
            if not math.isfinite(value):
                raise ValueError("line %d: %s is not finite" % (line, col))
            values.append(value)
        rows.append(tuple(values))
    if not rows:
        raise ValueError("the file has a header and no rows")
    return rows


def box_overlap(box_a, box_b):
    """The widest overlap of two (west, south, east, north) boxes, or None.

    A box whose west is greater than its east crosses the antimeridian. Its
    east is unwrapped by 360 degrees, and the second box is tried at three
    offsets. The overlap east may then exceed 180. When two boxes overlap in
    two places, the wider overlap wins; the first one found wins a tie.
    """
    east_a = box_a[2] + (360.0 if box_a[0] > box_a[2] else 0.0)
    east_b = box_b[2] + (360.0 if box_b[0] > box_b[2] else 0.0)
    south = max(box_a[1], box_b[1])
    north = min(box_a[3], box_b[3])
    best = None
    for shift in (0.0, 360.0, -360.0):
        west = max(box_a[0], box_b[0] + shift)
        east = min(east_a, east_b + shift)
        if west < east and south < north and (
                best is None or east - west > best[1] - best[0]):
            best = (west, east)
    if best is None:
        return None
    return best[0], south, best[1], north


def area_centre(bounds_a, bounds_b, prefer=None):
    """Centre of the overlap of two (west, south, east, north) boxes.

    prefer is the box of the most accurate operation. When it overlaps the
    two areas of use, the centre is taken inside it, so that the probe lies
    where PROJ has a real operation and not on a coast or at sea.
    """
    for bounds in (bounds_a, bounds_b):
        if bounds is None:
            raise ValueError("a CRS has no area of use; pass --point")
    box = box_overlap(bounds_a, bounds_b)
    if box is None:
        raise ValueError("the two CRS areas of use do not overlap; pass "
                         "--point")
    narrow = None if prefer is None else box_overlap(box, prefer)
    if narrow is not None:
        box = narrow
    lon = (box[0] + box[2]) / 2.0
    return ((lon + 180.0) % 360.0) - 180.0, (box[1] + box[3]) / 2.0


def box_span(box):
    """Degrees of longitude times degrees of latitude of a box."""
    width = box[2] - box[0] + (360.0 if box[0] > box[2] else 0.0)
    return width * (box[3] - box[1])


def best_operation_box(ops):
    """The box of the most accurate operation that has a known accuracy and a
    known area of use. The widest box wins a tie. None when no operation
    qualifies. Each op is a dict with 'accuracy' and 'box'."""
    best = None
    for op in ops:
        if op["accuracy"] < 0 or op["box"] is None:
            continue
        key = (op["accuracy"], -box_span(op["box"]))
        if best is None or key < best[0]:
            best = (key, op["box"])
    return None if best is None else best[1]


def in_area(lon, lat, bounds):
    """True when a point lies inside a (west, south, east, north) box. A box
    whose west is greater than its east crosses the antimeridian. A longitude
    counts at any multiple of 360 degrees, so 200 is 160 west."""
    west, south, east, north = bounds
    if not south <= lat <= north:
        return False
    if west > east:
        east += 360.0
    return any(west <= lon + shift <= east for shift in (-360.0, 0.0, 360.0))


def is_global(bounds):
    """True when a (west, south, east, north) box covers the whole globe."""
    return (bounds is not None and bounds[0] <= -180.0
            and bounds[1] <= -90.0 and bounds[2] >= 180.0
            and bounds[3] >= 90.0)


def wrap_lon(lon):
    """A longitude in degrees as a number in (-180, 180]. The PROJ reference
    for proj_area_set_bbox takes the longitudes of an area in the [-180,180]
    range, so the box around the probe 200 E is built from 160 W."""
    return 180.0 - ((180.0 - lon) % 360.0)


def valid_lonlat(x, y):
    """True when x and y can be a longitude and a latitude in degrees."""
    return -180.0 <= x <= 360.0 and -90.0 <= y <= 90.0


def version_at_least(text, minimum):
    """True when a dotted version text such as '3.8.0' is at least the tuple
    minimum. Text after the digits of a part, as in '3.5rc1', is ignored."""
    numbers = []
    for part in str(text).split(".")[:len(minimum)]:
        digits = ""
        for char in part:
            if not char.isdigit():
                break
            digits += char
        numbers.append(int(digits) if digits else 0)
    return tuple(numbers) >= tuple(minimum)


def probe_box(lon, lat, half):
    """A (west, south, east, north) box of half-width half around a point,
    held inside the longitude and latitude limits of the globe."""
    return (max(-180.0, lon - half), max(-90.0, lat - half),
            min(180.0, lon + half), min(90.0, lat + half))


def collect_points(explicit, control, emit):
    """Every point to probe: the --point values, then the rows of the control
    file or the emit file. PROJ picks the operation from the position, so the
    rows that are scored or written are probed too, not only --point."""
    return (list(explicit) + [(r[0], r[1]) for r in control]
            + [(r[0], r[1]) for r in emit])


_USERINFO = re.compile(
    r'(://)(?:[^/\s@:]*:[^\s"]*|[^/\s]*)@')
_SECRET_WORDS = (r"password|passwd|pwd|token|secret|api[-_]?key|key|sig|"
                 r"signature|auth")
_SECRET_PARAM = re.compile(
    r"(?i)([\w.-]*(?:%s)[\w.-]*)=[^&\s]+" % _SECRET_WORDS)


def redact(text):
    """Hide URL user:password and secret-looking query values. CRS text from
    --from and --to can be a URL, and the tool echoes it into logs. A name
    that holds a secret word hides its value, so db_password and authToken
    are hidden as well as password. A user:password with a slash in the
    password is hidden up to the last @ of the word."""
    text = _USERINFO.sub(r"\1***@", str(text))
    return _SECRET_PARAM.sub(r"\1=***", text)


def report_header(src, dst):
    """The first report line. CRS text can hold any character; a console may
    not print it."""
    return "datumcheck: %s -> %s" % (
        ascii_text(redact(src)), ascii_text(redact(dst)))


def ascii_text(text):
    """PROJ names can hold any character; a console may not print them."""
    return str(text).encode("ascii", "replace").decode("ascii")


def accuracy_text(accuracy):
    """Accuracy in metres, or 'unknown' when PROJ does not state it."""
    if accuracy < 0:
        return "unknown"
    return "%g m" % accuracy


def group_key(res):
    """What makes two probes one report group: the operation, the verdict,
    the better operations that are missing and the optional grids. Probes that
    differ in any of these must not share the advice of the first one."""
    return (res["desc"], res["verdict"],
            tuple(op["name"] for op in better_missing(res["accuracy"],
                                                      res["missing"])),
            tuple(res.get("optional", ())))


def group_probes(results):
    """One group per distinct group_key, in first-seen order, with a count."""
    groups = []
    index = {}
    for res in results:
        key = group_key(res)
        if key not in index:
            index[key] = len(groups)
            groups.append(dict(res, count=0))
        groups[index[key]]["count"] += 1
    return groups


def probe_lines(group):
    """The report lines for one group of probes."""
    verdict = group["verdict"]
    if verdict == OK and group.get("unchecked"):
        verdict = "OK (position not checked)"
    lines = ["%s  %d probe(s), first at %r, %r" % (
        verdict, group["count"], group["x"], group["y"]),
        "  PROJ used  %s (declared accuracy %s)" % (
            ascii_text(redact(group["desc"])),
            accuracy_text(group["accuracy"]))]
    better = better_missing(group["accuracy"], group["missing"])
    if group.get("optional") and group["verdict"] == NULL_SHIFT:
        lines.append("  the CRS names the optional grid(s) %s and the point "
                     "did not move through the step that holds them; "
                     "PROJ skips a missing optional grid "
                     "without a warning" % ascii_text(
                         redact(", ".join(group["optional"]))))
    if not better:
        if group["verdict"] == NULL_SHIFT and not group.get("optional"):
            lines.append("  no more accurate operation is known to PROJ here; "
                         "a grid cannot fix this pair")
        return lines
    seen = []
    for op in better:
        for grid in op["grids"]:
            name = grid["short_name"]
            if name in seen or grid.get("available", False):
                continue
            seen.append(name)
            where = grid["url"] if grid["direct_download"] else \
                "not on the PROJ CDN"
            lines.append("  needs      %s  %s  (operation accuracy %s)" % (
                ascii_text(name), ascii_text(where),
                accuracy_text(op["accuracy"])))
            if grid["direct_download"]:
                lines.append("  install    projsync --file %s" %
                             ascii_text(name))
    return lines


def control_line(summary):
    """The one-line control summary."""
    return ("control: %d rows, worst miss %.2f ftUS, mean miss %.2f ftUS, "
            "worst displacement %.4f acres of a %g acre parcel" % (
                summary["rows"], summary["worst_ft"], summary["mean_ft"],
                summary["worst_acres"], summary["parcel_acres"]))


# ------------------------------------------------------------------------ I/O

def _import_pyproj():
    """Import pyproj only when a transformation is about to run."""
    try:
        import pyproj
    except ImportError:
        raise RuntimeError(
            "pyproj was not found. Install it with: python -m pip install "
            "pyproj.")
    have_pyproj = getattr(pyproj, "__version__", "unknown")
    have_proj = getattr(pyproj, "proj_version_str", "unknown")
    if not (version_at_least(have_pyproj, MIN_PYPROJ)
            and version_at_least(have_proj, MIN_PROJ)):
        raise RuntimeError(
            "pyproj %s with PROJ %s is too old. datumcheck needs pyproj "
            "%d.%d and PROJ %d.%d or newer. PROJ 9.2 adds the NADCON5 "
            "operations; without them the report would say that no grid can "
            "fix a pair that a grid does fix. pyproj 3.5.0 reports PROJ "
            "9.2.0 and pyproj 3.4.0 reports 9.1.0." % (
                (have_pyproj, have_proj) + MIN_PYPROJ + MIN_PROJ))
    return pyproj


def area_bounds(pyproj, crs):
    """The (west, south, east, north) area of use of a CRS, or None. A CRS
    read from an ESRI .prj or a proj4 string carries no area of use, so the
    EPSG CRS that PROJ identifies it as (confidence 70 or more) lends its
    area."""
    area = crs.area_of_use
    if area is None:
        code = crs.to_epsg()
        area = None if code is None else             pyproj.CRS.from_epsg(code).area_of_use
    return None if area is None else (
        area.west, area.south, area.east, area.north)


def horizontal(crs):
    """The horizontal part of a compound CRS, else the CRS itself.

    A vertical unit change makes PROJ merge the datum step into one step with
    no parameters, which hides a zero shift. This tool checks the horizontal
    move only, so it asks PROJ for that move alone.
    """
    return crs.sub_crs_list[0] if crs.is_compound else crs


def _op_facts(op):
    """Steps, accuracy and name of a PROJ operation."""
    data = op.to_json_dict()
    return data.get("steps") or [data], op.accuracy, op.description


def _unavailable(pyproj, src, dst, lon, lat):
    """Operations around a probe that PROJ knows but cannot use."""
    area = pyproj.transformer.AreaOfInterest(
        *probe_box(lon, lat, PROBE_BOX_DEGREES))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        group = pyproj.transformer.TransformerGroup(
            src, dst, always_xy=True, allow_ballpark=True,
            area_of_interest=area)
    return [{"name": op.name, "accuracy": op.accuracy,
             "grids": [{"short_name": g.short_name, "url": g.url,
                        "direct_download": g.direct_download,
                        "available": g.available}
                       for g in op.grids]}
            for op in group.unavailable_operations]


def used_operation(pyproj, tf):
    """The operation a transformer used last, or the transformer itself when
    it holds one operation only and PROJ keeps no list of alternatives."""
    try:
        return tf.get_last_used_operation()
    except pyproj.exceptions.ProjError:
        return tf


def skipped_optional(pyproj, to_hub, x, y):
    """True when this side of the pair holds an optional grid and its own step
    to the WGS 84 hub left the point where it was."""
    hx, hy = to_hub.transform(x, y)
    steps = _op_facts(used_operation(pyproj, to_hub))[0]
    return bool(optional_grids(steps)) and unmoved(x, y, hx, hy)


def probe_one(pyproj, ctx, x, y):
    """Transform one point and judge the operation PROJ used for it."""
    gx, gy = ctx["tf"].transform(x, y)
    if not finite_pair(gx, gy):
        raise ValueError("PROJ returned no coordinate for %r, %r. The point "
                         "is outside what the source CRS supports, or a grid "
                         "it needs could not be read." % (x, y))
    lon, lat = ctx["to_lonlat"].transform(x, y)
    # A world-wide source (EPSG:4326) or a source with no known area cannot
    # refuse a latitude-first point, so the target area stands in. Otherwise
    # only the source is checked: data in one zone may be moved into a zone
    # that does not cover it.
    checks = [("source", ctx["bounds"], (lon, lat))]
    if ctx["bounds"] is None or is_global(ctx["bounds"]):
        checks = [("target", ctx["dst_bounds"],
                   ctx["dst_lonlat"].transform(gx, gy))]
    for role, bounds, where in checks:
        if bounds is not None and not in_area(where[0], where[1], bounds):
            raise ValueError(
                "the probe %r, %r lies outside the area of use of the %s "
                "CRS (west %g, south %g, east %g, north %g). PROJ chooses an "
                "operation from the position of each point, and out there "
                "only a world-wide ballpark offset or an operation made for "
                "another place applies, so the verdict would describe the "
                "probe, not your data. Give X first (easting, or longitude "
                "for a geographic CRS)." % ((x, y, role) + tuple(bounds)))
    steps, accuracy, desc = _op_facts(used_operation(pyproj, ctx["tf"]))
    # Looked up for every probe: the better operations depend on the position,
    # and one operation name can cover regions with different grids.
    missing = _unavailable(pyproj, ctx["src"], ctx["dst"], wrap_lon(lon), lat)
    null = is_null_op(steps, accuracy)
    optional = optional_grids(steps)
    if optional:
        if not (ctx["src"].is_geographic and ctx["dst"].is_geographic):
            raise ValueError(
                "the operation holds the optional grid(s) %s and datumcheck "
                "can tell whether such a grid was used only between two "
                "geographic CRS. Use EPSG codes." % ", ".join(optional))
        # Each side alone: a later step that does move the point must not
        # hide a skipped grid in an earlier one.
        null = (null or skipped_optional(pyproj, ctx["to_lonlat"], x, y)
                or skipped_optional(pyproj, ctx["dst_lonlat"], gx, gy))
    return {"x": x, "y": y, "desc": desc, "accuracy": accuracy,
            "missing": missing, "optional": optional,
            "unchecked": None in (ctx["bounds"], ctx["dst_bounds"])
            and not any(b is not None and not is_global(b)
                        for b in (ctx["bounds"], ctx["dst_bounds"])),
            "ballpark": uses_ballpark(steps),
            "verdict": judge(null, accuracy, missing)}


def offset_ft(dst, expected, got):
    """The (dx, dy) between two target coordinates, in US survey feet."""
    if dst.is_geographic:
        geod = dst.get_geod()
        dx = geod.inv(expected[0], expected[1], got[0], expected[1])[2]
        dy = geod.inv(expected[0], expected[1], expected[0], got[1])[2]
        return metres_to_ftus(dx), metres_to_ftus(dy)
    factor = dst.axis_info[0].unit_conversion_factor
    return (metres_to_ftus((got[0] - expected[0]) * factor),
            metres_to_ftus((got[1] - expected[1]) * factor))


def _best_box(pyproj, src, dst):
    """The area of use of the most accurate operation PROJ knows for the
    pair, whether or not this host has its grids. None when none is known."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        group = pyproj.transformer.TransformerGroup(
            src, dst, always_xy=True, allow_ballpark=False)
    ops = []
    for op in list(group.transformers) + list(group.unavailable_operations):
        area = op.area_of_use
        ops.append({"accuracy": op.accuracy, "box": None if area is None else
                    (area.west, area.south, area.east, area.north)})
    return best_operation_box(ops)


def default_probe(src, dst, to_src, prefer=None):
    """The centre of the overlap of both areas of use, in source units. With
    prefer, the centre of that part of the overlap which lies inside the box
    of the most accurate operation."""
    bounds = []
    for crs in (src, dst):
        area = crs.area_of_use
        bounds.append(None if area is None else
                      (area.west, area.south, area.east, area.north))
    lon, lat = area_centre(bounds[0], bounds[1], prefer)
    return to_src.transform(lon, lat)


def read_text(path):
    """Read a CSV file, tolerating the BOM Excel writes."""
    with io.open(path, "r", encoding="utf-8-sig", newline="") as handle:
        return handle.read()


DEFAULT_PROBE_NOTE = (
    "note: no --point, --control or --emit-control, so the probe is the centre "
    "of both areas of use, moved inside the area of the most accurate "
    "operation PROJ lists. It can lie offshore or outside every grid. Pass "
    "--point with a place in your data.")


UNCHECKED_NOTE = (
    "note: only a world-wide area of use, or none, is known for the two "
    "CRS, so the position of a probe was not checked. A northing-first or longitude/latitude point gets a "
    "verdict about the wrong place. Use EPSG codes to have it checked.")


def refuse_defaulted_ballpark(res):
    """Raise ValueError when the default probe cannot support its verdict.

    The centre of the two areas of use is often offshore, where PROJ falls
    back to a ballpark offset even on a host that holds every grid, and no
    listed grid can change that. Such a verdict describes the probe, not the
    data, so the run stops with exit 2 instead of failing a good host.
    """
    if (res["verdict"] == NULL_SHIFT and res["ballpark"]
            and not better_missing(res["accuracy"], res["missing"])):
        raise ValueError(
            "the default probe at %r, %r fell on a ballpark offset (%s) and "
            "no listed grid can change that. The centre of both areas of use "
            "can lie offshore or outside every grid, so this says nothing "
            "about your data. Pass --point with a place in your data." % (
                res["x"], res["y"], ascii_text(res["desc"])))


def refuse_missing_grids(crs):
    """Raise ValueError when a CRS names a grid that this host does not hold.

    A proj4 string such as +nadgrids=name.gsb on a CRS whose ellipsoid already
    matches the hub can be dropped by PROJ without a warning, so the run would
    report a clean pass for a datum step that never ran. An optional grid
    (name starts with @) is judged by the probe itself, and "null" is PROJ's
    own zero grid, which no file holds."""
    operation = crs.coordinate_operation
    missing = [] if operation is None else [
        grid.short_name for grid in operation.grids
        if not grid.available and not grid.short_name.startswith("@")
        and grid.short_name != "null"]
    if missing:
        raise ValueError(
            "the CRS names the grid(s) %s and this host does not hold them. "
            "PROJ can drop such a step without a warning, so the verdict "
            "would be a false clean. Install the grid with projsync, or use "
            "an EPSG code." % ", ".join(missing))


def run_check(args, out):
    """Run the whole check. Returns the exit code; writes the report to out."""
    pyproj = _import_pyproj()
    try:
        src = pyproj.CRS.from_user_input(args.src)
        dst = pyproj.CRS.from_user_input(args.dst)
    except pyproj.exceptions.CRSError as exc:
        raise ValueError("cannot read a CRS: %s" % exc)
    src, dst = horizontal(src), horizontal(dst)
    refuse_missing_grids(src)
    refuse_missing_grids(dst)
    tf = pyproj.Transformer.from_crs(src, dst, always_xy=True)
    ctx = {"src": src, "dst": dst, "tf": tf,
           "bounds": area_bounds(pyproj, src),
           "dst_bounds": area_bounds(pyproj, dst),
           "to_lonlat": pyproj.Transformer.from_crs(
               src, "EPSG:4326", always_xy=True),
           "dst_lonlat": pyproj.Transformer.from_crs(
               dst, "EPSG:4326", always_xy=True)}

    control = parse_rows(read_text(args.control), CONTROL_COLUMNS) \
        if args.control is not None else []
    emit = parse_rows(read_text(args.emit_control), POINT_COLUMNS) \
        if args.emit_control is not None else []
    points = collect_points(
        [check_point(x, y) for x, y in args.point or []], control, emit)
    defaulted = not points
    if defaulted:
        to_src = pyproj.Transformer.from_crs("EPSG:4326", src, always_xy=True)
        points = [default_probe(src, dst, to_src,
                                _best_box(pyproj, src, dst))]

    results = [probe_one(pyproj, ctx, x, y) for x, y in points]
    if defaulted:
        refuse_defaulted_ballpark(results[0])
    code = exit_code([r["verdict"] for r in results])
    report = [report_header(args.src, args.dst)]
    if defaulted:
        report.append(DEFAULT_PROBE_NOTE)
    unchecked = any(r["unchecked"] for r in results)
    if unchecked:
        report.append(UNCHECKED_NOTE)
    for group in group_probes(results):
        report.extend(probe_lines(group))

    if emit:
        if code != EXIT_OK:
            report.append("refused to emit control values: PROJ used a null "
                          "shift here, or a more accurate operation is "
                          "missing on this host")
            print("\n".join(report), file=sys.stderr)
            return code
        if unchecked:
            print(UNCHECKED_NOTE, file=sys.stderr)
        out.write("sx,sy,tx,ty\n")
        for sx, sy in emit:
            tx, ty = tf.transform(sx, sy)
            out.write("%.6f,%.6f,%.6f,%.6f\n" % (sx, sy, tx, ty))
        return EXIT_OK

    if control:
        misses = []
        for number, (sx, sy, tx, ty) in enumerate(control, 1):
            if dst.is_geographic and not valid_lonlat(tx, ty):
                raise ValueError(
                    "control row %d: the target values %r, %r cannot be a "
                    "longitude and a latitude in degrees. Give the control "
                    "values in the target CRS units, longitude first." % (
                        number, tx, ty))
            # Every control row was probed above, so its result is finite.
            misses.append(offset_ft(dst, (tx, ty), tf.transform(sx, sy)))
        summary = summarize_misses(misses, args.parcel_acres)
        report.append(control_line(summary))
        code = control_gate(code, summary, args.max_miss)
    report.append("RESULT: %s (exit %d)" % (
        {EXIT_OK: "no null shift found" if not unchecked else
         "no null shift found at a probe whose position was not checked",
         EXIT_NULL: NULL_SHIFT, EXIT_DEGRADED: DEGRADED,
         EXIT_MISS: CONTROL_MISS}[code], code))
    out.write("\n".join(report) + "\n")
    return code


# --------------------------------------------------------------------- arcpy

def _import_arcpy():
    """Import arcpy only for --arcpy. It ships with ArcGIS Pro alone."""
    try:
        import arcpy
    except (ImportError, RuntimeError) as exc:
        raise RuntimeError("arcpy could not be imported (%s). Run this with "
                           "ArcGIS Pro's Python, signed in or licensed."
                           % exc)
    return arcpy


def arcpy_crs(arcpy, text):
    """The arcpy SpatialReference of EPSG:2238, ESRI:102659 or a bare WKID."""
    match = re.match(r"(?i)(?:(?:EPSG|ESRI):)?(\d+)\Z", text.strip())
    if not match:
        raise ValueError("--arcpy needs a WKID such as EPSG:2238, got %s"
                         % ascii_text(text))
    try:
        return arcpy.SpatialReference(int(match.group(1)))
    except RuntimeError:
        raise ValueError("arcpy does not know the WKID %s" % match.group(1))


def arcpy_project(arcpy, src, dst, point, name):
    """A point through projectAs with the transformation name, or with none."""
    geometry = arcpy.PointGeometry(arcpy.Point(*point), src)
    moved = (geometry.projectAs(dst, name) if name
             else geometry.projectAs(dst)).firstPoint
    if moved is None or not finite_pair(moved.X, moved.Y):
        raise ValueError("arcpy could not project the point %r, %r" % point)
    return moved.X, moved.Y


def arcpy_offset_ft(arcpy, dst, expected, got):
    """The (dx, dy) between two target coordinates, in US survey feet."""
    if dst.type == "Geographic":
        start, end = (arcpy.PointGeometry(arcpy.Point(*p), dst)
                      for p in (expected, got))
        angle, metres = start.angleAndDistanceTo(end, "GEODESIC")
        feet = metres_to_ftus(metres)
        return (feet * math.sin(math.radians(angle)),
                feet * math.cos(math.radians(angle)))
    return tuple(metres_to_ftus((g - e) * dst.metersPerUnit)
                 for e, g in zip(expected, got))


def run_arcpy(args, out):
    """The check with --arcpy. Returns the exit code; writes to out."""
    arcpy = _import_arcpy()
    # projectAs reads this setting, and a job's own setting is not known here.
    arcpy.env.geographicTransformations = None
    src, dst = arcpy_crs(arcpy, args.src), arcpy_crs(arcpy, args.dst)
    control = parse_rows(read_text(args.control), CONTROL_COLUMNS) \
        if args.control is not None else []
    points = collect_points(
        [check_point(x, y) for x, y in args.point or []], control, [])
    xs, ys = zip(*points)
    listed = list(arcpy.ListTransformations(src, dst, arcpy.Extent(
        min(xs), min(ys), max(xs), max(ys), spatial_reference=src)))

    def through(name):
        return [arcpy_project(arcpy, src, dst, p, name) for p in points]

    def apart(ours, theirs):
        return [miss_ft(*arcpy_offset_ft(arcpy, dst, a, b))
                for a, b in zip(ours, theirs)]

    plain = through(None)
    try:
        used = through(args.transform) if args.transform else plain
    except ValueError:
        raise ValueError(
            "arcpy did not project with the transformation %s. For this pair "
            "it lists: %s" % (ascii_text(args.transform), ascii_text(
                ", ".join(listed[:ARCPY_COMPARED]) or "none")))
    null = bool(listed) and min(apart(used, plain)) < UNMOVED_FEET
    code = EXIT_NULL if null else EXIT_OK
    report = [report_header(args.src, args.dst) + "  (arcpy projectAs)",
              "%s  %d point(s), %s" % (
                  NULL_SHIFT if null else OK, len(points),
                  "with %s" % ascii_text(args.transform) if args.transform
                  else "with no transformation named")]
    if listed:
        report.append("  arcpy lists %d transformation(s). Farthest that a "
                      "point lands from the result above:" % len(listed))
        for name in listed[:ARCPY_COMPARED]:
            try:
                far = "%10.2f ftUS" % max(apart(used, through(name)))
            except ValueError:
                far = "   not usable at these points"
            report.append("  %s  %s" % (far, ascii_text(name)))
        if args.transform:
            report.append("  %10.2f ftUS  no transformation"
                          % max(apart(used, plain)))
    else:
        report.append("  arcpy lists no transformation: both sides use one "
                      "datum, or arcpy knows none for this pair")
    if control:
        for number, row in enumerate(control, 1):
            if dst.type == "Geographic" and not valid_lonlat(*row[2:]):
                raise ValueError("control row %d: the target values must be "
                                 "a longitude and a latitude in degrees"
                                 % number)
        summary = summarize_misses(
            [arcpy_offset_ft(arcpy, dst, row[2:], got)
             for row, got in zip(control, used[-len(control):])],
            args.parcel_acres)
        report.append(control_line(summary))
        code = control_gate(code, summary, args.max_miss)
    report.append("RESULT: %s (exit %d)" % (
        {EXIT_OK: "no null shift found", EXIT_NULL: NULL_SHIFT,
         EXIT_MISS: CONTROL_MISS}[code], code))
    out.write("\n".join(report) + "\n")
    return code


# ----------------------------------------------------------------------- CLI

def _parse(argv):
    ap = argparse.ArgumentParser(
        prog="datumcheck.py",
        description="Exit non-zero when PROJ moves data with a null-shift "
                    "operation. Reports the error in US survey feet and acres.",
        epilog="The check writes no file. Needs pyproj, or arcpy with "
               "--arcpy.",
        allow_abbrev=False,
    )
    ap.add_argument("--from", dest="src", metavar="CRS",
                    help="source CRS, such as EPSG:2237")
    ap.add_argument("--to", dest="dst", metavar="CRS",
                    help="target CRS, such as EPSG:2883")
    ap.add_argument("--point", action="append", nargs=2, type=float,
                    metavar=("X", "Y"),
                    help="a probe point in source CRS units, two numbers "
                         "with a space between; repeatable. Default: the "
                         "centre of both areas of use, moved inside the "
                         "area of the most accurate operation")
    ap.add_argument("--control", metavar="CSV",
                    help="known-good coordinates, columns sx,sy,tx,ty")
    ap.add_argument("--emit-control", dest="emit_control", metavar="CSV",
                    help="read points (columns sx,sy) and print control "
                         "rows to standard output")
    ap.add_argument("--parcel-acres", dest="parcel_acres", type=float,
                    default=DEFAULT_PARCEL_ACRES, metavar="ACRES",
                    help="parcel size for the displaced-acres figure "
                         "(default %g)" % DEFAULT_PARCEL_ACRES)
    ap.add_argument("--max-miss", dest="max_miss", type=float,
                    default=None, metavar="FEET",
                    help="with --control, exit 4 when the worst miss is "
                         "more than this many US survey feet and nothing "
                         "worse was found. Default: report, never gate")
    ap.add_argument("--arcpy", action="store_true",
                    help="check arcpy's projectAs instead of PROJ. Needs "
                         "ArcGIS Pro's Python, WKIDs, and --point or "
                         "--control")
    ap.add_argument("--transform", metavar="NAME",
                    help="with --arcpy, the transformation your script "
                         "names. Default: none, as in projectAs(sr)")
    ap.add_argument("--self-test", dest="self_test", action="store_true",
                    help="run the assertions and exit")
    return ap.parse_args(argv)


def main(argv=None):
    """Run the CLI. A fault in this tool exits 70, because 1 means a null
    shift was found."""
    try:
        return _run(argv)
    except Exception as exc:
        print("error: unexpected %s: %s. This is a fault in the tool, not a "
              "finding about the data." % (type(exc).__name__, redact(exc)),
              file=sys.stderr)
        sys.stderr.write(redact(traceback.format_exc()))
        return EXIT_FAULT


def _run(argv):
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        # argparse exits 2 for a flag it refuses, and 2 here means the check
        # could not run. A mistyped flag is a usage error.
        return EXIT_USAGE if exc.code == 2 else exc.code
    if args.self_test:
        return self_test()
    if not args.src or not args.dst:
        print("error: --from and --to are required. Use --self-test to verify "
              "the tool without them.", file=sys.stderr)
        return EXIT_USAGE
    if args.control is not None and args.emit_control is not None:
        print("error: --control and --emit-control cannot be used together.",
              file=sys.stderr)
        return EXIT_USAGE
    if not usable_parcel_acres(args.parcel_acres):
        print("error: --parcel-acres must be a positive number.",
              file=sys.stderr)
        return EXIT_USAGE
    if args.max_miss is not None and (
            args.control is None or not usable_max_miss(args.max_miss)):
        print("error: --max-miss needs --control and a number of feet that "
              "is zero or more.", file=sys.stderr)
        return EXIT_USAGE
    if args.transform is not None and not args.arcpy:
        print("error: --transform needs --arcpy.", file=sys.stderr)
        return EXIT_USAGE
    if args.arcpy and (args.emit_control is not None
                       or not (args.point or args.control is not None)):
        print("error: --arcpy needs --point or --control, and cannot be used "
              "with --emit-control.", file=sys.stderr)
        return EXIT_USAGE
    try:
        return (run_arcpy if args.arcpy else run_check)(args, sys.stdout)
    except (RuntimeError, ValueError, OSError) as exc:
        print("error: %s" % redact(exc), file=sys.stderr)
        return EXIT_ERROR


# ------------------------------------------------------------------ self-test

def self_test():
    """Run the assertions with PROJ pointed at an empty grid directory, in a
    temp directory that is removed even when one of them raises."""
    tmp = tempfile.mkdtemp(prefix="datumcheck-selftest-")
    saved = dict((k, os.environ.get(k)) for k in ISOLATION_ENV)
    try:
        user_dir = os.path.join(tmp, "proj-user")
        os.mkdir(user_dir)
        os.environ["PROJ_USER_WRITABLE_DIRECTORY"] = user_dir
        os.environ["PROJ_NETWORK"] = "OFF"
        try:
            _import_pyproj()
        except RuntimeError as exc:
            print("self-test: the real PROJ checks need pyproj. %s" % exc)
            return EXIT_ERROR
        return _self_test(tmp, user_dir)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(tmp, ignore_errors=True)


def _self_test(tmp, user_dir):
    """Assertions over the decision core, then over real PROJ with no grids.
    The only network is a stub server on 127.0.0.1, no credentials. The only
    files are the ones under tmp."""
    passed = [0]
    failed = []

    def check(cond, label):
        if cond:
            passed[0] += 1
            print("PASS  %s" % label)
        else:
            failed.append(label)
            print("FAIL  %s" % label)

    def raises(fn, label):
        try:
            fn()
        except ValueError:
            check(True, label)
        except Exception as exc:
            check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            check(False, "%s (no error raised)" % label)

    def run_cli(argv):
        """main() with its output captured, so the self-test stays readable."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def write(name, text):
        path = os.path.join(tmp, name)
        with io.open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        return path

    def step(name, params, kind="Transformation"):
        return {"type": kind, "name": name, "parameters": [
            {"name": "p%d" % i, "value": v} for i, v in enumerate(params)]}

    def listing():
        return sorted(os.listdir(tmp))

    print("datumcheck self-test: temporary files and loopback only, no "
          "credentials")
    print("-" * 68)

    # ---- units and areas
    check(abs(metres_to_ftus(1200.0 / 3937.0) - 1.0) < 1e-12,
          "1200/3937 of a metre is exactly one US survey foot")
    check(abs(metres_to_ftus(1.0) - 3.28083333) < 1e-7,
          "one metre is 3.2808333 US survey feet")
    check(displaced_acres(1.0, 0.0, 0.0) == 0.0,
          "a parcel that did not move displaces no acres")
    side = math.sqrt(43560.0)
    check(abs(displaced_acres(1.0, 30.0, 40.0) - 0.30784) < 1e-4,
          "a one acre parcel moved 30 ft east and 40 ft north displaces "
          "0.3078 acres")
    check(displaced_acres(1.0, -30.0, -40.0)
          == displaced_acres(1.0, 30.0, 40.0),
          "the direction of the move does not change the displaced acres")
    check(displaced_acres(1.0, side, 0.0) == 1.0
          and displaced_acres(1.0, 1e6, 1e6) == 1.0,
          "a move of one side or more displaces the whole parcel, never more "
          "than the parcel")
    check(abs(displaced_acres(4.0, 30.0, 40.0)
              - (174240.0 - (math.sqrt(174240.0) - 30.0)
                 * (math.sqrt(174240.0) - 40.0)) / 43560.0) < 1e-12,
          "a four acre parcel uses a square of 174240 square feet")
    raises(lambda: displaced_acres(0.0, 1.0, 1.0),
           "a parcel of zero acres is refused")
    raises(lambda: displaced_acres(float("nan"), 1.0, 1.0),
           "a parcel of nan acres is refused  <-- pinned defect")
    raises(lambda: displaced_acres(float("inf"), 1.0, 1.0),
           "a parcel of infinite acres is refused")
    raises(lambda: displaced_acres(1e305, 1.0, 1.0),
           "a parcel whose area overflows is refused, not printed as nan "
           "acres  <-- pinned defect")
    check(usable_parcel_acres(1.0) and usable_parcel_acres(1e-5)
          and not usable_parcel_acres(-1.0)
          and not usable_parcel_acres(1e305),
          "a parcel size is usable when it is positive and its area is "
          "finite")
    check(abs(displaced_acres(1e-5, 0.3, 0.0) * 43560.0 - 0.198) < 1e-9
          and abs(displaced_acres(1e-5, 0.0, 0.3) * 43560.0 - 0.198) < 1e-9,
          "a parcel smaller than a square foot displaces its true share")
    check(abs(miss_ft(30.0, 40.0) - 50.0) < 1e-12,
          "a 30 and 40 foot offset is a 50 foot miss")
    summary = summarize_misses([(30.0, 40.0), (0.0, 0.0)], 1.0)
    check(summary["rows"] == 2 and summary["worst_ft"] == 50.0
          and summary["mean_ft"] == 25.0
          and abs(summary["worst_acres"] - 0.30784) < 1e-4,
          "the summary holds the worst miss, the mean and the worst acres")
    check("worst miss 50.00 ftUS" in control_line(summary)
          and "0.3078 acres of a 1 acre parcel" in control_line(summary),
          "the control line states feet and acres")

    # ---- what counts as a null shift
    ballpark = step("Ballpark geographic offset from NAD83 to NAD83(2011)",
                    [0.0, 0.0])
    zero = step("NAD83 to NAD83(2011) (1)", [0, 0, 0])
    real = step("NAD83(HARN) to WGS 84 (3)", [-0.991, 1.9072, 0.5129])
    grid = {"type": "Transformation", "name": "NAD83 to NAD83(HARN) (7)",
            "parameters": [{"name": "file", "value": "us_noaa_FL.tif"}]}
    proj = step("SPCS83 Florida North zone", [29, -84.5], kind="Conversion")
    check(is_null_step(ballpark, -1.0),
          "a Ballpark step is a null shift")
    check(is_null_step(step("Ballpark geographic offset from A to B", []), 1.0)
          and not is_null_step(step("Geographic offset from A to B", []), 1.0),
          "a Ballpark step is null by its name even with no parameters  "
          "<-- pinned defect")
    check(is_null_step(zero, 1.0),
          "a zero translation of declared accuracy 1 m is a null shift")
    check(not is_null_step(zero, 0.0),
          "a zero offset of accuracy 0 is the same datum and is not flagged"
          "  <-- pinned defect")
    check(not is_null_step(real, 3.0),
          "a translation with real values is not a null shift")
    check(not is_null_step(grid, 0.05),
          "a grid step carries a file name and is not a null shift")
    check(is_null_step(step("x", ["null"]), -1.0)
          and is_null_step(step("x", ["null,null"]), -1.0)
          and not is_null_step(step("x", ["null"]), 0.0),
          "a datum step whose only grid is PROJ's built-in null grid is a "
          "null shift  <-- pinned defect")
    check(not is_null_step(step("x", ["conus,null"]), -1.0)
          and not is_null_step(step("x", ["nullgrid.gsb"]), -1.0)
          and not is_null_step(step("x", ["NULL"]), -1.0)
          and not is_null_step(step("x", ["null", 1.5]), -1.0),
          "a list that holds a real grid, a longer name or a real number "
          "beside null is not a null shift")
    check(not is_null_step(proj, 1.0),
          "a map projection step is not a datum step")
    check(not is_null_step({"type": "Transformation", "name": "x"}, 1.0),
          "a transformation with no parameters is not called null")
    check(not is_null_step(step("x", [0, None]), 1.0)
          and not is_null_step(step("x", [0, True]), 1.0)
          and not is_null_step(step("x", [0, False]), 1.0),
          "a parameter that is not a number is never read as zero")
    check(not is_null_step(step("x", [0, 0, 0.001]), 1.0),
          "one non-zero parameter makes the step real")
    check(not is_null_step(step("x", [-1.0, -2.0, -3.0]), 1.0)
          and not is_null_step(step("x", [1.0, 2.0, 3.0]), 1.0),
          "translations that are all negative, or all positive, are real")
    check(is_null_step(zero, -1.0) and is_null_step(zero, 0.5),
          "a zero translation of unknown or sub-metre accuracy is still a "
          "null shift")
    check(is_null_op([proj, zero, proj], 1.0),
          "an operation whose only datum step is null is null")
    check(is_null_op([zero, ballpark], 1.0),
          "an operation whose datum steps are all null is null")
    check(not is_null_op([zero, real], 5.0),
          "a chain with one real step is not null")
    check(not is_null_op([proj, proj], 0.0),
          "an operation with no datum step shifts nothing and needs nothing")
    bare = step("Ballpark geographic offset from A to B", [])
    check(is_null_step(bare, -1.0) and not is_null_step(
        step("ballpark geographic offset from A to B", []), -1.0)
        and not is_null_step(step("Helmert from A to B", []), -1.0),
          "a Ballpark step with no parameters is null by its name alone, and "
          "a nameless parameterless step is not")
    check(uses_ballpark([proj, bare]) and uses_ballpark([zero, ballpark])
          and not uses_ballpark([proj, zero, real])
          and not uses_ballpark([step("Ballpark x", [], kind="Conversion")]),
          "uses_ballpark finds a Ballpark datum step and nothing else")
    grids = [{"short_name": "us_noaa_FL.tif", "url": "https://cdn.example/x",
              "direct_download": True}]
    unavailable = [{"name": "a", "accuracy": 0.05, "grids": grids},
                   {"name": "b", "accuracy": -1.0, "grids": []},
                   {"name": "c", "accuracy": 9.0, "grids": []}]
    check([o["name"] for o in better_missing(5.0, unavailable)] == ["a"],
          "only a known, more accurate unavailable operation counts")
    check([o["name"] for o in better_missing(-1.0, unavailable)]
          == ["a", "c"],
          "against an unknown accuracy every known accuracy is better")
    check(better_missing(0.01, unavailable) == [],
          "an unavailable operation that is less accurate is ignored")
    check(better_missing(5.0, [{"name": "n", "grids": []}]) == [],
          "an unavailable operation with no stated accuracy is ignored")
    exact = [{"name": "e", "accuracy": 0.0, "grids": []}]
    check(better_missing(5.0, exact) == exact
          and better_missing(-1.0, exact) == exact
          and better_missing(0.0, exact) == [],
          "an unavailable operation of accuracy 0 beats any worse operation "
          "and never beats another exact one")
    check(judge(True, 1.0, []) == NULL_SHIFT
          and judge(False, 5.0, unavailable) == DEGRADED
          and judge(False, 0.05, unavailable) == OK
          and judge(False, 1.0, []) == OK,
          "the verdict is null shift, degraded or ok in that order")
    gate = {"worst_ft": 50.0}
    check(control_gate(EXIT_OK, gate, None) == EXIT_OK
          and control_gate(EXIT_OK, gate, 50.0) == EXIT_OK
          and control_gate(EXIT_OK, gate, 49.9) == EXIT_MISS
          and control_gate(EXIT_NULL, gate, 1.0) == EXIT_NULL
          and control_gate(EXIT_DEGRADED, gate, 1.0) == EXIT_DEGRADED,
          "a control limit turns only a clean run into exit 4  "
          "<-- pinned defect")
    check(usable_max_miss(0.0) and usable_max_miss(5.5)
          and not usable_max_miss(-0.1) and not usable_max_miss(math.inf)
          and not usable_max_miss(float("nan")),
          "a control limit is a finite number of zero or more")
    check(exit_code([OK, DEGRADED, NULL_SHIFT]) == 1
          and exit_code([OK, DEGRADED]) == 3 and exit_code([OK]) == 0,
          "one null shift among the probes decides the exit code")

    nad27 = step("Transformation from unknown to NAD83",
                 ["@conus,@alaska,file.gsb"])
    check(optional_grids([nad27, proj]) == ["@conus", "@alaska"],
          "the optional grids of a datum step are the names that start with @")
    check(optional_grids([grid, zero, proj]) == []
          and optional_grids([step("x", [1.5, "@plain.gsb"], kind="Conversion")])
          == [] and optional_grids([{"type": "Transformation"}]) == [],
          "a required grid, a number, a conversion and a step with no "
          "parameters hold no optional grid")
    check(unmoved(-82.0, 29.0, -82.0, 29.000000000000004)
          and not unmoved(-82.0, 29.0, -81.9998, 29.0)
          and not unmoved(-82.0, 29.0, -82.0, 29.0002),
          "a point that moved by 0.0002 degrees in either axis moved")

    # ---- input parsing
    check(finite_pair(1.0, 2.0) and not finite_pair(1.0, float("inf"))
          and not finite_pair(float("-inf"), 2.0)
          and not finite_pair(float("nan"), 2.0)
          and not finite_pair(1.0, float("nan")),
          "a pair is finite only when both numbers are")
    check(check_point(-82.0, 29.2) == (-82.0, 29.2),
          "a finite point passes")
    raises(lambda: check_point(1.0, float("nan")),
           "a point with nan is refused  <-- pinned defect")
    raises(lambda: check_point(float("inf"), 2.0),
           "a point with inf is refused")
    check(parse_rows("sx,sy\n1,2\n3,4\n", POINT_COLUMNS)
          == [(1.0, 2.0), (3.0, 4.0)],
          "rows parse to float tuples")
    check(parse_rows("sx,sy,note\n1,2,x\n", POINT_COLUMNS) == [(1.0, 2.0)],
          "extra columns are ignored")
    raises(lambda: parse_rows("sx,ty\n1,2\n", POINT_COLUMNS),
           "a header without the column is refused")
    raises(lambda: parse_rows("sx,sy\n", POINT_COLUMNS),
           "a header with no rows is refused")
    try:
        parse_rows("", POINT_COLUMNS)
    except ValueError as exc:
        check("it has no columns" in str(exc),
              "an empty file says it has no columns")
    raises(lambda: parse_rows("", POINT_COLUMNS),
           "an empty file is refused")
    raises(lambda: parse_rows("sx,sy\n1,2\n3,abc\n", POINT_COLUMNS),
           "a word in a number column is refused")
    try:
        parse_rows("sx,sy\n1,2\n3,abc\n", POINT_COLUMNS)
    except ValueError as exc:
        check("line 3" in str(exc),
              "the error names the line the bad value is on")
    raises(lambda: parse_rows("sx,sy\n1,2\n3\n", POINT_COLUMNS),
           "a short row is refused, not read as zero  <-- pinned defect")
    raises(lambda: parse_rows("sx,sy\n1,nan\n", POINT_COLUMNS),
           "a nan coordinate is refused")
    raises(lambda: parse_rows("sx,sy\n1,%s\n" % ("9" * 200000), POINT_COLUMNS),
           "a field over 128 KiB is refused as bad input, not a tool fault  "
           "<-- pinned defect")
    raises(lambda: parse_rows("sx,sy\n1,2\n3,4\x00\n", POINT_COLUMNS),
           "a NUL byte in a number is refused as bad input on every Python "
           "version  <-- pinned defect")
    check(area_centre((-90, 20, -70, 40), (-80, 30, -60, 50)) == (-75.0, 35.0),
          "the default probe is the centre of the overlap")
    raises(lambda: area_centre(None, (0, 0, 1, 1)),
           "a CRS with no area of use is refused")
    check(area_centre((170, 0, -170, 10), (175, 2, -175, 8)) == (-180.0, 5.0),
          "areas that cross the antimeridian overlap across it")
    check(area_centre((-130, 0, -70, 10), (170, 0, -100, 10))[0] == -115.0,
          "a box over the antimeridian meets a box beside it  "
          "<-- pinned defect")
    raises(lambda: area_centre((0, 0, 1, 1), (5, 5, 6, 6)),
           "two areas of use that do not overlap are refused")
    raises(lambda: area_centre((0, 0, 1, 1), (1, 0, 2, 1)),
           "two areas of use that only touch along a meridian are refused")
    raises(lambda: area_centre((0, 0, 1, 1), (0, 1, 1, 2)),
           "two areas of use that only touch along a parallel are refused")
    wide = area_centre((167.65, 14.92, -47.74, 86.46), (-180, -90, 180, 90))
    check(abs(wide[0] + 113.87) < 0.01 and abs(wide[1] - 50.69) < 0.01,
          "a continent box over the antimeridian is centred in its wider "
          "overlap with the globe, not in the Bering Sea sliver  "
          "<-- pinned defect")
    check(area_centre((170, 0, -170, 10), (-180, 0, 180, 10))[0] == 175.0,
          "when two overlaps are as wide as each other the first one wins")
    check(area_centre((150, 0, -170, 10), (-180, 0, 180, 10))[0] == 165.0,
          "the first overlap is kept when a later one is narrower")
    check(area_centre((20, 0, -10, 50), (-180, -90, 180, 90))
          == (-95.0, 25.0)
          and area_centre((-180, -90, 180, 90), (20, 0, -10, 50))
          == (-95.0, 25.0),
          "a box with west east of its east crosses the antimeridian, "
          "whatever its north is, in either argument")
    conus = (-124.79, 23.82, -66.91, 49.38)
    check(area_centre((-172.0, 23.0, -47.0, 86.0), (-180, -90, 180, 90),
                      prefer=conus) == (-95.85, 36.6)
          and area_centre((-172.0, 23.0, -47.0, 86.0), (-180, -90, 180, 90),
                          prefer=(10, 10, 20, 20))
          == area_centre((-172.0, 23.0, -47.0, 86.0), (-180, -90, 180, 90)),
          "a preferred box moves the default probe inside it, and a "
          "preferred box that misses the overlap is ignored  "
          "<-- pinned defect")
    check(box_overlap((0, 0, 2, 2), (1, 1, 3, 3)) == (1, 1, 2, 2)
          and box_overlap((0, 0, 1, 1), (2, 2, 3, 3)) is None
          and box_overlap((170, 0, -170, 10), (175, 2, -175, 8))
          == (175, 2, 185, 8),
          "the overlap of two boxes is a box, or None when they miss, and "
          "it unwraps the antimeridian")
    ops = [{"accuracy": 1.0, "box": (0, 0, 10, 10)},
           {"accuracy": -1.0, "box": (0, 0, 1, 1)},
           {"accuracy": 0.1, "box": None},
           {"accuracy": 0.5, "box": (0, 0, 2, 2)},
           {"accuracy": 0.5, "box": (0, 0, 4, 4)},
           {"accuracy": 0.5, "box": (0, 0, 3, 3)}]
    check(best_operation_box(ops) == (0, 0, 4, 4)
          and best_operation_box(ops[:3]) == (0, 0, 10, 10)
          and best_operation_box(ops[1:3]) is None
          and best_operation_box([]) is None,
          "the best operation is the most accurate one with a known "
          "accuracy and a known area, the widest area winning a tie")
    check(box_span((170, 0, -170, 10)) == 200.0
          and box_span((0, 0, 4, 5)) == 20.0,
          "the span of a box that crosses the antimeridian is unwrapped")
    check(in_area(-82, 29, conus) and not in_area(29.2, -82, conus)
          and not in_area(0, 91, conus) and not in_area(200, 50, conus)
          and in_area(175, 5, (170, 0, -170, 10))
          and in_area(-175, 5, (170, 0, -170, 10))
          and not in_area(0, 5, (170, 0, -170, 10))
          and in_area(280, 40, conus) and not in_area(-280, 40, conus)
          and in_area(-190, 5, (170, 0, -170, 10))
          and not in_area(-200, 5, (170, 0, -170, 10))
          and in_area(180, 5, (170, 0, 180, 10))
          and in_area(-180, 5, (-180, 0, -170, 10)),
          "a point is in an area when both its coordinates are, across the "
          "antimeridian too")
    check(wrap_lon(200.0) == -160.0 and wrap_lon(-190.0) == 170.0
          and wrap_lon(180.0) == 180.0 and wrap_lon(-180.0) == 180.0
          and wrap_lon(-82.0) == -82.0 and wrap_lon(540.0) == 180.0
          and wrap_lon(0.0) == 0.0,
          "a longitude is wrapped into (-180, 180] before PROJ is asked for "
          "the operations around it  <-- pinned defect")
    check(valid_lonlat(-82.0, 29.0) and valid_lonlat(359.0, -90.0)
          and not valid_lonlat(600001.5, 1199999.6)
          and not valid_lonlat(-82.0, 91.0) and not valid_lonlat(-181.0, 0.0)
          and not valid_lonlat(361.0, 0.0),
          "a longitude and latitude in degrees are in range")
    here = types.SimpleNamespace(area_of_use=types.SimpleNamespace(
        west=-90.0, south=20.0, east=-70.0, north=40.0))
    there = types.SimpleNamespace(area_of_use=types.SimpleNamespace(
        west=-80.0, south=30.0, east=-60.0, north=50.0))
    nowhere = types.SimpleNamespace(area_of_use=None)
    to_src = types.SimpleNamespace(transform=lambda lon, lat: (lon * 2, lat * 3))
    check(default_probe(here, there, to_src) == (-150.0, 105.0),
          "the default probe is the overlap of the source and the target "
          "areas of use, converted to source units")
    raises(lambda: default_probe(here, nowhere, to_src),
           "a CRS without an area of use cannot give a default probe")
    check(probe_box(10.0, 20.0, 0.5) == (9.5, 19.5, 10.5, 20.5),
          "a probe box is the point plus and minus the half width")
    check(probe_box(-179.75, -89.75, 0.5) == (-180.0, -90.0, -179.25, -89.25)
          and probe_box(179.75, 89.75, 0.5) == (179.25, 89.25, 180.0, 90.0),
          "a probe box never leaves the globe")
    edge = probe_box(0.0, 0.0, PROBE_BOX_DEGREES)
    check(0.0 < edge[2] - edge[0] < 0.1 and 0.0 < edge[3] - edge[1] < 0.1,
          "the probe box is under a tenth of a degree wide, so another "
          "region's grids are not asked about")
    check(collect_points([(1.0, 2.0)], [(3.0, 4.0, 5.0, 6.0)], [])
          == [(1.0, 2.0), (3.0, 4.0)]
          and collect_points([], [], [(7.0, 8.0)]) == [(7.0, 8.0)]
          and collect_points([], [], []) == [],
          "the control and emit rows are probed as well as the --point "
          "values  <-- pinned defect")
    check(report_header("a\u03b1", "EPSG:4326")
          == "datumcheck: a? -> EPSG:4326",
          "the report header prints ASCII whatever the CRS text holds  "
          "<-- pinned defect")
    check(ascii_text("R\xe9seau") == "R?seau",
          "a name with an accent prints as ASCII")
    check(accuracy_text(-1.0) == "unknown" and accuracy_text(0.05) == "0.05 m"
          and accuracy_text(0.0) == "0 m",
          "an unknown accuracy prints as unknown and an exact one as 0 m")

    # ---- the report
    one = {"x": 1.0, "y": 2.0, "desc": "op one", "accuracy": 5.0,
           "missing": unavailable, "verdict": DEGRADED}
    two = dict(one, x=3.0, verdict=DEGRADED)
    three = dict(one, desc="op two", missing=[], verdict=NULL_SHIFT,
                 accuracy=-1.0)
    groups = group_probes([one, two, three])
    check([g["count"] for g in groups] == [2, 1]
          and groups[0]["x"] == 1.0,
          "probes group by operation and keep the first point")
    four = dict(one, desc="op three")
    check([g["desc"] for g in group_probes([one, four, two])]
          == ["op one", "op three"],
          "probes with the same verdict but different operations form "
          "separate groups")
    # two probes of one operation, one degraded and one clean, are two groups
    # whichever comes first
    clean = dict(one, missing=[], verdict=OK)
    check([g["verdict"] for g in group_probes([clean, one])] == [OK, DEGRADED]
          and [g["verdict"] for g in group_probes([one, clean])]
          == [DEGRADED, OK]
          and [g["count"] for g in group_probes([one, clean, one])] == [2, 1],
          "probes of one operation with different verdicts or missing grids "
          "are separate groups, so the first one's advice is not reused  "
          "<-- pinned defect")
    # each element of the group key is pinned alone: the two probes below
    # differ in exactly one of missing grids, verdict or optional grids
    alaska = dict(one, missing=[{"name": "alaska op", "accuracy": 0.05,
                                 "grids": grids}])
    hawaii = dict(one, missing=[{"name": "hawaii op", "accuracy": 0.05,
                                 "grids": grids}])
    check(len(group_probes([alaska, hawaii])) == 2
          and len(group_probes([alaska, dict(alaska, x=9.0)])) == 1,
          "probes of one operation and verdict that miss different grids are "
          "separate groups  <-- pinned defect")
    check(len(group_probes([one, dict(one, verdict=NULL_SHIFT)])) == 2
          and len(group_probes([one, dict(one, verdict=DEGRADED)])) == 1,
          "probes of one operation and the same missing grids that differ "
          "only in verdict are separate groups  <-- pinned defect")
    check(len(group_probes([one, dict(one, optional=["@conus"])])) == 2
          and len(group_probes([dict(one, optional=["@conus"]),
                                dict(one, optional=["@conus"])])) == 1,
          "probes that differ only in their optional grids are separate "
          "groups  <-- pinned defect")
    other_grid = dict(one, missing=[{"name": "z", "accuracy": 0.01,
                                     "grids": []}])
    other_optional = dict(one, optional=["@conus"])
    check(len(group_probes([one, other_grid])) == 2
          and len(group_probes([one, other_optional])) == 2
          and len(group_probes([one, dict(one)])) == 1,
          "probes with one verdict that differ only in the missing grids, or "
          "only in the optional grids, are separate groups  "
          "<-- pinned defect")
    text = "\n".join(probe_lines(groups[0]))
    check("needs      us_noaa_FL.tif  https://cdn.example/x" in text
          and "install    projsync --file us_noaa_FL.tif" in text
          and "(operation accuracy 0.05 m)" in text,
          "a degraded group names the grid, where to get it, and projsync")
    nogrid = "\n".join(probe_lines(groups[1]))
    check("a grid cannot fix this pair" in nogrid,
          "a null shift with nothing better says no grid can fix it")
    check("a grid cannot fix" not in "\n".join(probe_lines(
        dict(groups[0], missing=[], verdict=OK))),
        "a clean group prints no grid advice")
    opt = dict(groups[1], optional=["@conus", "@alaska"])
    opt_text = "\n".join(probe_lines(opt))
    check("optional grid(s) @conus, @alaska" in opt_text
          and "did not move" in opt_text
          and "a grid cannot fix" not in opt_text
          and "optional grid" not in "\n".join(probe_lines(
              dict(groups[0], optional=["@conus"]))),
          "a null shift from a missing optional grid says so, and a clean "
          "probe does not")
    half = [{"name": "a", "accuracy": 0.05, "grids": [
        {"short_name": "have.tif", "url": "https://cdn.example/have",
         "direct_download": True, "available": True},
        {"short_name": "lack.tif", "url": "https://cdn.example/lack",
         "direct_download": True, "available": False}]}]
    half_text = "\n".join(probe_lines(dict(groups[0], missing=half)))
    check("lack.tif" in half_text and "have.tif" not in half_text,
          "a grid that is already installed is not listed as needed  "
          "<-- pinned defect")
    off_cdn = [{"name": "a", "accuracy": 0.5, "grids": [
        {"short_name": "a.gsb", "url": "", "direct_download": False},
        {"short_name": "a.gsb", "url": "", "direct_download": False}]}]
    off_text = "\n".join(probe_lines(dict(groups[0], missing=off_cdn)))
    check("not on the PROJ CDN" in off_text and "projsync" not in off_text
          and off_text.count("a.gsb") == 1,
          "a grid off the CDN is listed once and gets no projsync line")

    # ---- the parser: nothing here writes, and no flag may be shortened
    code, out, err = run_cli(["--hel"])
    check(code == 64 and "unrecognized arguments: --hel" in err,
          "a prefix --hel of --help is refused  <-- pinned defect")
    code, out, err = run_cli(["--emit", "x.csv", "--from", "a", "--to", "b"])
    check(code == 64 and "unrecognized arguments" in err,
          "a prefix --emit of --emit-control is refused  <-- pinned defect")
    check(run_cli(["--cont", "x.csv", "--from", "a", "--to", "b"])[0] == 64,
          "a prefix --cont of --control is refused  <-- pinned defect")
    check(run_cli(["--po", "1", "2", "--from", "a", "--to", "b"])[0] == 64,
          "a prefix --po of --point is refused  <-- pinned defect")
    check(run_cli(["--par", "2", "--from", "a", "--to", "b"])[0] == 64,
          "a prefix --par of --parcel-acres is refused")
    check(run_cli(["--fr", "a", "--to", "b"])[0] == 64,
          "a prefix --fr of --from is refused")
    code, out, err = run_cli(["--from", "a", "--to", "b", "--apply"])
    check(code == 64 and "unrecognized arguments: --apply" in err,
          "there is no --apply, so none can be shortened to --ap")
    code, out, err = run_cli(["--from", "a", "--to", "b", "--ap"])
    check(code == 64 and "unrecognized arguments: --ap" in err,
          "the literal write-flag prefix --ap is refused  <-- pinned defect")
    check(run_cli([])[0] == 64, "a run with no CRS is a usage error")
    check(run_cli(["--from", "EPSG:2237"])[0] == 64,
          "a run with one CRS is a usage error")
    check(run_cli(["--help"])[0] == 0, "--help still exits 0")
    base = ["--from", "EPSG:2237", "--to", "EPSG:2883"]
    check(run_cli(base + ["--parcel-acres", "0"])[0] == 64
          and run_cli(base + ["--parcel-acres", "nan"])[0] == 64
          and run_cli(base + ["--parcel-acres", "inf"])[0] == 64
          and run_cli(base + ["--parcel-acres", "1e308"])[0] == 64,
          "a parcel of zero, nan, infinite or overflowing acres is a usage "
          "error  <-- pinned defect")
    check(run_cli(base + ["--control", "a", "--emit-control", "b"])[0] == 64,
          "--control and --emit-control together are a usage error")
    check(run_cli(base + ["--point", "-82.0,29.2"])[0] == 64,
          "a west longitude written as one X,Y word is a usage error, "
          "not a silent zero  <-- pinned defect")

    # ---- pyproj missing or too old
    real_module = _import_pyproj()
    sys.modules["pyproj"] = None
    try:
        code, out, err = run_cli(base)
    finally:
        sys.modules["pyproj"] = real_module
    check(code == 2 and "pyproj was not found" in err,
          "a missing pyproj exits 2 and says how to install it")
    sys.modules["pyproj"] = None
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            blocked = self_test()
    finally:
        sys.modules["pyproj"] = real_module
    check(blocked == 2 and "the real PROJ checks need pyproj" in buf.getvalue(),
          "--self-test without pyproj says so and exits 2, not 70  "
          "<-- pinned defect")
    codes = []
    for have in (("3.4.1", "9.1.0"), ("3.8.0", "9.1.0"), ("3.4.1", "9.2.0"),
                 None):
        old = types.ModuleType("pyproj")
        if have:
            old.__version__, old.proj_version_str = have
        sys.modules["pyproj"] = old
        try:
            code, out, err = run_cli(base)
        finally:
            sys.modules["pyproj"] = real_module
        codes.append((code, "needs pyproj 3.5 and PROJ 9.2" in err))
    check(codes == [(2, True)] * 4,
          "a pyproj older than 3.5, a PROJ older than 9.2, or a pyproj that "
          "reports no version exits 2 and names the versions it needs  "
          "<-- pinned defect")
    older = types.ModuleType("pyproj")
    older.__version__, older.proj_version_str = "3.4.0", "9.1.0"
    sys.modules["pyproj"] = older
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            blocked = self_test()
    finally:
        sys.modules["pyproj"] = real_module
    check(blocked == 2 and "needs pyproj 3.5 and PROJ 9.2" in buf.getvalue()
          and "PASS" not in buf.getvalue(),
          "--self-test on pyproj 3.4 says what it needs and exits 2, not 70  "
          "<-- pinned defect")
    check(version_at_least("3.5.0", (3, 5)) and version_at_least("3.8.0", (3, 5))
          and version_at_least("10.0", (9, 2)) and version_at_least("9.2", (9, 2))
          and version_at_least("3.5rc1", (3, 5))
          and version_at_least("3.10.2.post1", (3, 5))
          and not version_at_least("3.4.1", (3, 5))
          and not version_at_least("9.1.0", (9, 2))
          and not version_at_least("9", (9, 2)) and version_at_least("10", (9, 2))
          and not version_at_least("", (3, 5))
          and not version_at_least("unknown", (3, 5)),
          "a version text compares by its first two numbers and an unreadable "
          "one is too old")

    # ---- real PROJ with the grids hidden
    pyproj = real_module
    same = os.path.normcase(os.path.realpath(pyproj.datadir.get_user_data_dir()))
    check(same == os.path.normcase(os.path.realpath(user_dir)),
          "PROJ looks for grids only in the empty temp directory")
    check(not [f for f in os.listdir(user_dir)
               if f.lower().endswith((".tif", ".gsb"))],
          "that directory holds no grid")
    nad83_2011 = ["--from", "EPSG:4269", "--to", "EPSG:6318",
                  "--point", "-82.0", "29.2"]
    code, out, err = run_cli(nad83_2011)
    check(code == 1 and "NULL SHIFT" in out and "RESULT: NULL SHIFT (exit 1)"
          in out,
          "NAD83 to NAD83(2011) without grids is a null shift and exits 1")
    check("PROJ used  " in out and "declared accuracy 1 m" in out,
          "the report names the operation PROJ used and its stated accuracy")
    check("needs      " in out and "install    projsync --file " in out,
          "the report names a grid and the projsync command that fetches it")
    fl = ["--from", "EPSG:2237", "--to", "EPSG:2883",
          "--point", "500000", "1500000"]
    code, out, err = run_cli(fl)
    check(code == 3 and "DEGRADED" in out and ".tif" in out,
          "Florida West to North without grids is degraded and exits 3")
    code, out, err = run_cli(["--from", "EPSG:6440", "--to", "EPSG:6440",
                              "--point", "600000", "160000"])
    check(code == 0 and "no null shift found" in out and ".tif" not in out,
          "one datum to itself needs no shift and exits 0")
    code, out, err = run_cli(["--from", "EPSG:4326", "--to", "EPSG:4979",
                              "--point", "-82.0", "29.2"])
    check(code == 0,
          "a single-operation transformer is read through its own JSON and "
          "its Null geographic offset is not flagged  <-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:6318", "--to", "EPSG:4326",
                              "--point", "-82.0", "29.2"])
    code2, out2, err2 = run_cli(["--from", "EPSG:4258", "--to", "EPSG:4326",
                                 "--point", "10", "50"])
    check(code == 1 and code2 == 1
          and "NAD83(2011) to WGS 84 (1)" in out
          and "ETRS89 to WGS 84 (1)" in out2
          and "a grid cannot fix this pair" in out
          and "a grid cannot fix this pair" in out2,
          "NAD83(2011) and ETRS89 to WGS 84 are declared zero shifts with "
          "no better operation, so they exit 1 on any host")
    code, out, err = run_cli(["--from", "EPSG:6440", "--to", "EPSG:6440"])
    check(code == 0 and "probe(s), first at" in out
          and "the probe is the centre of both areas of use" in out,
          "with no --point the centre of both areas of use is probed, and "
          "the report says so")
    code, out, err = run_cli(["--from", "EPSG:6318", "--to", "EPSG:6783"])
    check(code == 2 and out == "" and "default probe" in err
          and "ballpark offset" in err and "Pass --point" in err,
          "a default probe that falls offshore on a ballpark offset exits 2 "
          "and asks for --point instead of failing a good host  "
          "<-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4258", "--to", "EPSG:4326"])
    check(code == 1 and "RESULT: NULL SHIFT (exit 1)" in out
          and "a grid cannot fix this pair" in out,
          "a default probe on a declared zero shift is still a null shift")
    code, out, err = run_cli(["--from", "EPSG:4267", "--to", "EPSG:4269"])
    check(code in (1, 2, 3),
          "a default probe never exits 0 for a pair that needs a grid")
    code, out, err = run_cli(["--from", "EPSG:2237", "--to", "EPSG:4326"])
    where = out.split("first at ")[1].split("\n")[0].split(", ")
    lon, lat = pyproj.Transformer.from_crs(
        "EPSG:2237", "EPSG:4326", always_xy=True).transform(
            float(where[0]), float(where[1]))
    area = pyproj.CRS.from_user_input("EPSG:2237").area_of_use
    check(area.west < lon < area.east and area.south < lat < area.north,
          "the default probe of a zone to the globe lies inside the zone")
    code, out, err = run_cli(["--from", "EPSG:4326", "--to", "EPSG:4326",
                              "--point", "-82", "29", "--point", "-81", "30"])
    check(code == 0 and "2 probe(s)" in out,
          "two --point flags are two probes under one operation")

    # one operation name can cover regions with different grid coverage: the
    # lookup of the missing grids must follow the position of each probe
    hi = ["--from", "EPSG:4152", "--to", "EPSG:4269"]
    nihoa = ["--point", "-161.92", "23.06"]
    oahu = ["--point", "-157.86", "21.31"]
    codes = [run_cli(hi + pts)[0] for pts in
             (oahu, nihoa, oahu + nihoa, nihoa + oahu)]
    check(codes == [3, 0, 3, 3],
          "Oahu alone is degraded, Nihoa alone is clean, and the pair exits 3 "
          "in either order  <-- pinned defect")
    code, out, err = run_cli(hi + nihoa + oahu)
    check(out.count("probe(s)") == 2 and "us_noaa_hihpgn.tif" in out,
          "the clean Nihoa probe and the degraded Oahu probe are reported "
          "apart, with the grids for Oahu  <-- pinned defect")

    # the same operation name serves Alaska and Hawaii, whose grids differ
    code, out, err = run_cli(
        ["--from", "EPSG:4269", "--to", "EPSG:6318", "--point", "-82", "29",
         "--point", "-150", "62", "--point", "-157.8", "21.3"])
    check(out.count("probe(s)") == 3
          and "nad83_1992_alaska.tif" in out and code == 1,
          "probes in Florida, Alaska and Hawaii are three groups, and Alaska "
          "names its own grids  <-- pinned defect")

    # an optional grid that is not on the host is skipped without a warning
    legacy = ("+proj=longlat +datum=NAD27 +nadgrids=@conus,@alaska,@ntv2_0.gsb,"
              "@ntv1_can.dat +no_defs")
    code, out, err = run_cli(["--from", legacy, "--to", "EPSG:4269",
                              "--point", "-82", "29"])
    check(code == 1 and "RESULT: NULL SHIFT (exit 1)" in out
          and "optional grid(s) @conus" in out
          and "a grid cannot fix" not in out,
          "a proj4 NAD27 definition whose optional grids are missing does not "
          "move the point and exits 1  <-- pinned defect")
    for secret in ("hunter2", "pa?ss"):
        code, out, err = run_cli(
            ["--from", "+proj=longlat +datum=NAD27 +nadgrids=@http://user:%s"
             "@127.0.0.1:9/conus.gsb +no_defs" % secret, "--to", "EPSG:4326",
             "--point", "-82", "29"])
        check(code == 1 and "optional grid(s)" in out
              and secret not in out + err and "http://***@127.0.0.1" in out,
              "a credential in an optional grid URL is not echoed in the "
              "report body (%s)  <-- pinned defect" % secret.replace("?", "q"))
    # a later step that moves the point must not hide the skipped grid
    classic = ("+proj=longlat +ellps=clrk66 +nadgrids=@conus,@alaska,"
               "@ntv2_0.gsb,@ntv1_can.dat +no_defs")
    code, out, err = run_cli(["--from", classic, "--to", "EPSG:4152",
                              "--point", "-82", "29"])
    check(code == 1 and "optional grid(s) @conus" in out
          and "RESULT: NULL SHIFT (exit 1)" in out,
          "a skipped optional grid is found when the target step moves the "
          "point, source side  <-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4152", "--to", classic,
                              "--point", "-82", "29"])
    check(code == 1 and "optional grid(s) @conus" in out,
          "a skipped optional grid is found when the source step moves the "
          "point, target side  <-- pinned defect")
    code, out, err = run_cli(["--from", "+proj=longlat +datum=NAD27 "
                              "+nadgrids=null +no_defs", "--to", "EPSG:4269",
                              "--point", "-82", "29"])
    check(code == 1 and "RESULT: NULL SHIFT (exit 1)" in out,
          "a proj4 NAD27 definition with +nadgrids=null moves nothing and "
          "exits 1, not 0  <-- pinned defect")
    code, out, err = run_cli(["--from", "+proj=utm +zone=17 +datum=NAD27 "
                              "+nadgrids=@conus +no_defs", "--to", "EPSG:4269",
                              "--point", "400000", "3200000"])
    check(code == 2 and "optional grid(s) @conus" in err,
          "an optional grid between a projected and a geographic CRS cannot "
          "be judged and exits 2, not 0  <-- pinned defect")

    # a vertical unit change must not hide the zero horizontal shift
    code, out, err = run_cli(["--from", "EPSG:6438+5703", "--to",
                              "EPSG:4326+6360", "--point", "600000", "1200000"])
    plain = run_cli(["--from", "EPSG:6438+5703", "--to", "EPSG:4326+5703",
                     "--point", "600000", "1200000"])[0]
    check(code == 1 and plain == 1 and "RESULT: NULL SHIFT (exit 1)" in out,
          "a compound CRS pair with a vertical unit change is judged on its "
          "horizontal part and exits 1  <-- pinned defect")
    check(horizontal(pyproj.CRS.from_user_input("EPSG:6438+5703")).to_epsg()
          == 6438 and horizontal(pyproj.CRS.from_user_input("EPSG:6438"))
          .to_epsg() == 6438,
          "the horizontal part of a compound CRS is its first component")

    # a control file whose truth sits 30 ft east and 40 ft north of the result
    tf = pyproj.Transformer.from_crs("EPSG:2237", "EPSG:2883", always_xy=True)
    rows = ["sx,sy,tx,ty"]
    for sx, sy in ((500000.0, 1500000.0), (510000.0, 1510000.0)):
        gx, gy = tf.transform(sx, sy)
        rows.append("%r,%r,%r,%r" % (sx, sy, gx + 30.0, gy + 40.0))
    control = write("control.csv", "\n".join(rows) + "\n")
    before = listing()
    code, out, err = run_cli(base + ["--control", control])
    check(code == 3 and "worst miss 50.00 ftUS" in out
          and "mean miss 50.00 ftUS" in out
          and "worst displacement 0.3078 acres of a 1 acre parcel" in out,
          "a control file 30 ft east and 40 ft north reports a 50.00 ftUS "
          "miss and 0.3078 acres")
    check(listing() == before,
          "checking against a control file writes nothing")
    with open(control, encoding="utf-8") as handle:
        bom = write("bom.csv", chr(0xFEFF) + handle.read())
    code, out, err = run_cli(base + ["--control", bom])
    check(code == 3 and "worst miss 50.00 ftUS" in out,
          "a control file saved by Excel with a byte order mark reads the "
          "same  <-- pinned defect")
    code, out, err = run_cli(base + ["--control", control,
                                     "--parcel-acres", "4"])
    check("of a 4 acre parcel" in out
          and "worst displacement 0.6432 acres" in out,
          "the same 50 ft miss displaces 0.6432 acres of a four acre parcel")
    check("first at 500000.0, 1500000.0" in out and "2 probe(s)" in out,
          "the control rows are the probe points when no --point is given")

    # a control limit turns a measured miss into an exit code, only on request
    same = ["--from", "EPSG:2236", "--to", "EPSG:2236"]
    ctl50 = write("ctl50.csv", "sx,sy,tx,ty\n600000,1200000,600050,1200000\n"
                  "610000,1210000,610000,1210040\n")
    code, out, err = run_cli(same + ["--control", ctl50])
    check(code == 0 and "worst miss 50.00 ftUS" in out
          and "RESULT: no null shift found (exit 0)" in out,
          "a control miss of 50 ft without --max-miss is reported and exits "
          "0, as documented")
    code, out, err = run_cli(same + ["--control", ctl50, "--max-miss", "10"])
    check(code == 4 and "worst miss 50.00 ftUS" in out
          and "RESULT: CONTROL MISS (exit 4)" in out,
          "a control miss of 50 ft over --max-miss 10 exits 4, not 0  "
          "<-- pinned defect")
    check(run_cli(same + ["--control", ctl50, "--max-miss", "50.1"])[0] == 0
          and run_cli(same + ["--control", ctl50, "--max-miss", "49.9"])[0] == 4
          and run_cli(same + ["--control", ctl50, "--max-miss", "0"])[0] == 4,
          "a worst miss under --max-miss passes, one over it exits 4, and a "
          "limit of zero fails any miss")
    code, out, err = run_cli(base + ["--control", control, "--max-miss", "1"])
    check(code == 3 and "RESULT: DEGRADED (exit 3)" in out,
          "a missing grid keeps exit 3 when the control also misses by more "
          "than --max-miss")
    check(run_cli(same + ["--max-miss", "5"])[0] == 64
          and run_cli(same + ["--control", ctl50, "--max-miss", "-1"])[0] == 64
          and run_cli(same + ["--control", ctl50, "--max-miss", "nan"])[0] == 64
          and run_cli(same + ["--control", ctl50, "--max-miss", "inf"])[0] == 64
          and run_cli(same + ["--control", ctl50, "--max-mis", "5"])[0] == 64,
          "--max-miss without --control, or negative, nan, infinite or "
          "abbreviated, is a usage error")

    # a geographic target measures with a geodesic, not with degrees
    gx, gy = pyproj.Transformer.from_crs(
        "EPSG:2237", "EPSG:4269", always_xy=True).transform(500000.0, 1500000.0)
    geo = write("geo.csv", "sx,sy,tx,ty\n500000.0,1500000.0,%r,%r\n"
                % (gx, gy + 0.0001))
    code, out, err = run_cli(["--from", "EPSG:2237", "--to", "EPSG:4269",
                              "--control", geo])
    worst = float(out.split("worst miss ")[1].split(" ftUS")[0])
    check(36.2 < worst < 36.5,
          "0.0001 degrees of latitude at 29 degrees north is a 36.3 ftUS "
          "miss against a geographic target")
    dst_crs = pyproj.CRS.from_user_input("EPSG:6440")
    check(abs(offset_ft(dst_crs, (0.0, 0.0), (1.0, 0.0))[0]
              - 3.280833333) < 1e-6,
          "a metre target CRS converts one metre to 3.28 feet, not one foot")
    ftus_crs = pyproj.CRS.from_user_input("EPSG:2883")
    check(abs(offset_ft(ftus_crs, (0.0, 0.0), (1.0, 0.0))[0] - 1.0)
          < 1e-12 and abs(ftus_crs.axis_info[0].unit_conversion_factor
                          - 1200.0 / 3937.0) < 1e-15,
          "EPSG records the US survey foot as 1200/3937 of a metre")

    geo_crs = pyproj.CRS.from_user_input("EPSG:4269")
    two_axis = offset_ft(geo_crs, (-82.0, 29.0), (-81.9999, 29.0001))
    check(abs(two_axis[0] - 31.97) < 0.05 and abs(two_axis[1] - 36.36) < 0.05,
          "a geographic target measures east and north on separate meridian "
          "and parallel arcs, 31.97 and 36.36 ftUS for 0.0001 degrees each")

    # a latitude-first point, or a point off the map, is refused, because
    # PROJ answers there with a ballpark offset and the verdict would be
    # about the probe, not about the data
    geo_pair = ["--from", "EPSG:4269", "--to", "EPSG:4326"]
    code, out, err = run_cli(geo_pair + ["--point", "29.2", "-82"])
    check(code == 2 and "outside the area of use of the source CRS" in err
          and "Give X first" in err,
          "a latitude-first --point on a geographic source exits 2, not 1 or "
          "0 by chance  <-- pinned defect")
    check(run_cli(geo_pair + ["--point", "0", "91"])[0] == 2
          and run_cli(geo_pair + ["--point", "-30", "50"])[0] == 2
          and run_cli(["--from", "EPSG:2236", "--to", "EPSG:6438",
                       "--point", "5000000", "5000000"])[0] == 2,
          "a probe outside the area of use of the source CRS exits 2  "
          "<-- pinned defect")
    # EPSG:4326 covers the world, so the target area has to catch the same
    # mistake; the intended order is probed and gets a real verdict
    for target in ("EPSG:4269", "EPSG:6318", "EPSG:4267"):
        world = ["--from", "EPSG:4326", "--to", target]
        code, out, err = run_cli(world + ["--point", "29.2", "-82"])
        good = run_cli(world + ["--point", "-82", "29.2"])
        check(code == 2 and "area of use of the target CRS" in err
              and "Give X first" in err and good[0] != 2
              and "area of use" not in good[2],
              "a latitude-first --point from EPSG:4326 to %s exits 2, not a "
              "false NULL SHIFT  <-- pinned defect" % target)
    legacy_dst = "+proj=longlat +ellps=GRS80 +towgs84=0,0,0 +no_defs"
    check("area of use" not in run_cli(
        ["--from", "EPSG:4326", "--to", legacy_dst, "--point", "29.2",
         "-82"])[2],
          "a world-wide source and a target with no area of use is probed, "
          "not refused  <-- pinned defect")
    # 200 E is 160 W: inside the area, which crosses the antimeridian
    code, out, err = run_cli(geo_pair + ["--point", "200", "50"])
    check(code in (1, 3) and "outside the area of use" not in err,
          "a longitude written east of 180 that wraps into the area of use "
          "is probed, not refused  <-- pinned defect")

    # an ESRI .prj (WKT1_ESRI) or a proj4 string has no area of use of its
    # own; PROJ identifies it as an EPSG CRS, and that CRS lends the area
    prj = pyproj.CRS.from_epsg(26717).to_wkt(version="WKT1_ESRI")
    check(pyproj.CRS.from_wkt(prj).area_of_use is None
          and area_bounds(pyproj, pyproj.CRS.from_wkt(prj)) is not None,
          "an ESRI .prj has no area of use of its own and borrows the one of "
          "the EPSG CRS it matches  <-- pinned defect")
    prj_pair = ["--from", prj, "--to", "EPSG:2883"]
    good = run_cli(prj_pair + ["--point", "400000", "3200000"])
    swapped = run_cli(prj_pair + ["--point", "3200000", "400000"])
    lonlat = run_cli(prj_pair + ["--point", "-82", "29"])
    check(good[0] in (1, 3) and "area of use" not in good[2]
          and swapped[0] == 2 and "area of use of the source CRS" in swapped[2]
          and lonlat[0] == 2 and "RESULT" not in swapped[1] + lonlat[1],
          "an ESRI .prj source refuses a northing-first and a lon/lat point "
          "like its EPSG twin, not a false exit 0  <-- pinned defect")
    code, out, err = run_cli(["--from", "+proj=longlat +datum=NAD27 +no_defs",
                              "--to", "EPSG:4269", "--point", "29.2", "-82"])
    check(code == 2 and "area of use of the source CRS" in err,
          "a latitude-first point on a proj4 string that PROJ identifies as "
          "EPSG:4267 exits 2, not a Ballpark verdict  <-- pinned defect")
    unknown = "+proj=longlat +ellps=GRS80 +towgs84=0,0,0 +no_defs"
    code, out, err = run_cli(["--from", unknown, "--to", "EPSG:4269",
                              "--point", "29.2", "-82"])
    check(code == 2 and "area of use of the target CRS" in err,
          "a source with no known area is checked against the target area  "
          "<-- pinned defect")
    shifted = "+proj=longlat +ellps=clrk66 +towgs84=-8,160,176 +no_defs"
    code, out, err = run_cli(["--from", shifted, "--to", unknown,
                              "--point", "-82", "29.2"])
    check(code == 0 and "position of a probe was not checked" in out
          and "RESULT: no null shift found at a probe whose position was not "
          "checked (exit 0)" in out,
          "two CRS with no area of use warn that the position was not "
          "checked and do not claim a plain OK  <-- pinned defect")
    check("OK (position not checked)  1 probe(s)" in out
          and "OK  1 probe(s)" not in out,
          "the verdict line of an unchecked probe says the position was not "
          "checked, not a bare OK  <-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4326", "--to", "EPSG:4979",
                              "--point", "-82.0", "29.2"])
    check("not checked" not in out,
          "two world-wide CRS carry no unchecked-position note")
    pts = write("unchecked.csv", "sx,sy\n-82,29.2\n")
    code, out, err = run_cli(["--from", shifted, "--to", unknown,
                              "--emit-control", pts])
    check(code == 0 and out.startswith("sx,sy,tx,ty\n")
          and "position of a probe was not checked" in err,
          "--emit-control for CRS with no area of use warns on stderr while "
          "the CSV on stdout stays clean  <-- pinned defect")

    # the default probe lies where the most accurate operation applies, not
    # at sea (the old centre of the two areas, -128.1 44.8, is in the Pacific)
    code, out, err = run_cli(["--from", "EPSG:4269", "--to", "EPSG:6318"])
    where = out.split("first at ")[1].split("\n")[0].split(", ")
    check(-124.79 < float(where[0]) < -66.91
          and 23.82 < float(where[1]) < 49.38 and float(where[0]) > -125.0
          and abs(float(where[0]) + 128.115) > 1.0,
          "the default probe of NAD83 to NAD83(2011) lies in the CONUS "
          "NADCON5 area, not offshore  <-- pinned defect")

    # control values for a geographic target must be degrees
    units = write("units.csv", "sx,sy,tx,ty\n600000,1200000,600001.5,1199999.6\n")
    code, out, err = run_cli(["--from", "EPSG:2236", "--to", "EPSG:4269",
                              "--control", units])
    check(code == 2 and "control row 1" in err and "nan" not in out
          and "RESULT" not in out,
          "control values in projected units for a geographic target exit 2 "
          "and print no nan  <-- pinned defect")

    # an empty path is a path, not a flag that was not passed
    empty_ctl = run_cli(base + ["--control", ""])
    empty_emit = run_cli(base + ["--emit-control", ""])
    check(empty_ctl[0] == 2 and empty_emit[0] == 2 and empty_emit[1] == ""
          and run_cli(base + ["--control", "", "--emit-control", ""])[0] == 64,
          "an empty --control or --emit-control is an unreadable file, exit "
          "2, not a flag that was left out  <-- pinned defect")

    # emit-control is the hand-off from a host that has the grids
    pts = write("pts.csv", "sx,sy\n600000,1500000\n610000,1510000\n")
    pts_same = write("pts-same.csv", "sx,sy\n600000,160000\n610000,170000\n")
    code, out, err = run_cli(["--from", "EPSG:6440", "--to", "EPSG:6440",
                              "--emit-control", pts_same])
    check(code == 0 and out.startswith("sx,sy,tx,ty\n")
          and out.count("\n") == 3,
          "--emit-control prints a header and one row per point")
    pts_geo = write("ptsgeo.csv", "sx,sy\n-82,29\n")
    code, out_geo, err = run_cli(["--from", "EPSG:4326", "--to", "EPSG:3857",
                                  "--emit-control", pts_geo])
    want = pyproj.Transformer.from_crs(
        "EPSG:4326", "EPSG:3857", always_xy=True).transform(-82.0, 29.0)
    cells = out_geo.split("\n")[1].split(",")
    check(code == 0 and abs(float(cells[2]) - want[0]) < 1e-5
          and abs(float(cells[3]) - want[1]) < 1e-5 and want[0] != -82.0,
          "--emit-control writes the transformed target, not a copy of the "
          "source  <-- pinned defect")
    emitted = write("emitted.csv", out)
    code, out2, err = run_cli(["--from", "EPSG:6440", "--to", "EPSG:6440",
                               "--control", emitted])
    check(code == 0 and "worst miss 0.00 ftUS" in out2,
          "the emitted rows read back as a control file with a zero miss")
    before = listing()
    code, out, err = run_cli(["--from", "EPSG:2237", "--to", "EPSG:2883",
                              "--emit-control", pts])
    check(code == 3 and "sx,sy" not in out
          and "refused to emit control values" in err and listing() == before,
          "a host without the grids refuses to emit control values and "
          "writes nothing  <-- pinned defect")

    # the operation depends on the position, so every row is probed, not only
    # the --point values (ED50 to ETRS89 is a real operation at 10 E 50 N and
    # a ballpark offset at 3 W 54 N when the grids are missing)
    ed50 = ["--from", "EPSG:4230", "--to", "EPSG:4258", "--point", "10", "50"]
    near = write("near.csv", "sx,sy\n10,50\n")
    far = write("far.csv", "sx,sy\n-3,54\n")
    code, out, err = run_cli(ed50 + ["--emit-control", near])
    check(code == 0 and out.startswith("sx,sy,tx,ty\n10.000000,50.000000,"),
          "an emit row in a covered area is written")
    code, out, err = run_cli(ed50 + ["--emit-control", far])
    check(code == 1 and out == "" and "NULL SHIFT" in err
          and "refused to emit control values" in err,
          "an emit row in a fallback area is refused even when --point sits "
          "in a covered area  <-- pinned defect")
    ctl = write("ctl.csv", "sx,sy,tx,ty\n-3,54,-2.99,54.003\n")
    code, out, err = run_cli(ed50 + ["--control", ctl])
    check(code == 1 and "RESULT: NULL SHIFT (exit 1)" in out
          and "first at -3.0, 54.0" in out,
          "a control row in a fallback area decides the exit code even when "
          "--point sits in a covered area  <-- pinned defect")
    huge = write("huge.csv", "sx,sy\n600000,1500000\n1e30,1e30\n")
    code, out, err = run_cli(base + ["--point", "500000", "1500000",
                                     "--emit-control", huge])
    check(code == 2 and "no coordinate" in err and out == "",
          "an emit row PROJ cannot transform exits 2 and prints no truth  "
          "<-- pinned defect")

    # a CRS name with a character the console cannot print
    greek = ('GEOGCS["\u03b1",DATUM["D_WGS_1984",SPHEROID["WGS_1984",'
             '6378137,298.257223563]],PRIMEM["Greenwich",0],'
             'UNIT["Degree",0.0174532925199433]]')
    narrow = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    with contextlib.redirect_stdout(narrow):
        code = main(["--from", greek, "--to", "EPSG:4326",
                     "--point", "-82", "29"])
    narrow.flush()
    check(code == 0 and b"datumcheck: GEOGCS[" in narrow.buffer.getvalue(),
          "a CRS with a Greek letter in its name is checked, not lost to a "
          "console encoding error  <-- pinned defect")

    # PROJ network mode: PROJ calls out and PROJ writes cache.db, this tool
    # does neither. The stub answers 404, so the run reads no grid.
    asked = []

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(404)
            self.end_headers()

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    net_dir = os.path.join(tmp, "proj-net")
    os.mkdir(net_dir)
    env = dict(os.environ, PROJ_NETWORK="ON",
               PROJ_USER_WRITABLE_DIRECTORY=net_dir,
               PROJ_NETWORK_ENDPOINT="http://127.0.0.1:%d" %
               server.server_address[1])
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__)] + fl, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        # a CRS taken from data can name a URL, and PROJ itself requests it
        first = list(asked)
        del asked[:]
        subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--from",
             "+proj=longlat +ellps=GRS80 +nadgrids=http://127.0.0.1:%d/"
             "evil.gsb +no_defs" % server.server_address[1], "--to",
             "EPSG:4326", "--point", "-82", "29"], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        evil = list(asked)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    check(proc.returncode in (0, 1, 2, 3) and len(first) > 0
          and all(path.endswith(".tif") for path in first),
          "with PROJ_NETWORK=ON the run asks only the endpoint for grid "
          "files, and the tool takes no URL from its input")
    check("/evil.gsb" in evil,
          "with PROJ_NETWORK=ON a URL inside a CRS string from data makes PROJ "
          "request it, so do not feed untrusted CRS text to this tool")
    check(os.listdir(net_dir) == ["cache.db"],
          "with PROJ_NETWORK=ON PROJ writes cache.db to its user directory "
          "and nothing else is written")

    # failures that must stop the run, not pass it
    code, out, err = run_cli(["--from", "EPSG:9999999", "--to", "EPSG:2883"])
    check(code == 2 and "cannot read a CRS" in err,
          "an unknown CRS exits 2")
    code, out, err = run_cli(["--from", "https://user:SECRET1@host.invalid/x",
                              "--to", "EPSG:4326", "--point", "-82", "29"])
    check(code == 2 and "cannot read a CRS" in err and "SECRET1" not in err
          and "SECRET1" not in out,
          "a credential in --from URL text is not echoed in the CRS error  "
          "<-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4326", "--to",
                              "+proj=longlat +datum=WGS84 "
                              "+title=https://u:SECRET2@h.invalid/x"
                              "?token=SECRET3", "--point", "-82", "29"])
    check(code == 0 and "SECRET2" not in out + err
          and "SECRET3" not in out + err and "https://***@h.invalid" in out,
          "a credential in a valid --to string is not echoed in the report header  "
          "<-- pinned defect")
    check(redact("ftp://u:p@ss@h/x?apikey=K1&b=2") == "ftp://***@h/x?apikey=***&b=2"
          and redact("EPSG:4326") == "EPSG:4326",
          "redact hides a user:password that holds an @ and leaves a plain "
          "code alone")
    check(redact("http://user:pa?ss@h/x") == "http://***@h/x"
          and redact("http://user:pa#ss@h/x") == "http://***@h/x"
          and redact("http://h/x?a=b@c") == "http://h/x?a=b@c",
          "redact hides a password that holds ? or #, and leaves an @ "
          "after the host alone  <-- pinned defect")
    check(all("SECRET" not in redact(text) for text in (
        "db_password=SECRET", "x?authToken=SECRET", "x?api-key=SECRET",
        "x?client_secret=SECRET&key=SECRET", "x?sig=SECRET",
        "https://user:SE/CRET@host/x", "https://TOKEN-SECRET@host/x"))
          and redact("x?datum=WGS84&units=m") == "x?datum=WGS84&units=m",
          "redact hides a value whose name only ends in a secret word, and "
          "a user:password whose password holds a slash  <-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4269", "--to",
                              "https://grids.invalid/x.gsb?client_secret="
                              "CSECRET456&key=KEYVAL789", "--point", "-82",
                              "29"])
    check(code == 2 and "CSECRET456" not in err + out
          and "KEYVAL789" not in err + out,
          "client_secret and key values in a CRS URL are not echoed in the "
          "CRS error  <-- pinned defect")
    code, out, err = run_cli(["--from", "EPSG:4269", "--to",
                              "+proj=longlat +datum=NAD83 +no_defs "
                              "+sig=SASTOKEN123", "--point", "-82", "29"])
    check(code == 0 and "SASTOKEN123" not in out + err,
          "a +sig value in a valid CRS string is not echoed in the report "
          "header  <-- pinned defect")
    named = ('GEOGCS["https://u:SECRETN@h.invalid/x",DATUM["https://u:'
             'SECRETD@h.invalid/d",SPHEROID["Clarke_1866",6378206.4,'
             '294.9786982]],PRIMEM["Greenwich",0],UNIT["Degree",'
             '0.0174532925199433]]')
    code, out, err = run_cli(["--from", named, "--to", "EPSG:4269",
                              "--point", "-82", "29"])
    check(code == 1 and "PROJ used" in out and "SECRETN" not in out + err
          and "SECRETD" not in out + err,
          "a credential in a CRS or datum name is not echoed on the PROJ "
          "used line  <-- pinned defect")
    def fake_crs(*grids):
        listed = [types.SimpleNamespace(short_name=name, available=have)
                  for name, have in grids]
        return types.SimpleNamespace(
            coordinate_operation=types.SimpleNamespace(grids=listed))

    refuse_missing_grids(fake_crs(("null", False), ("@conus", False),
                                  ("held.gsb", True)))
    refuse_missing_grids(types.SimpleNamespace(coordinate_operation=None))
    raises(lambda: refuse_missing_grids(fake_crs(("null", False),
                                                 ("lost.gsb", False))),
           "a CRS grid that is neither null, optional nor held is refused  "
           "<-- pinned defect")
    code, out, err = run_cli(["--from", "+proj=longlat +nadgrids="
                              "nosuchfile.gsb", "--to", "EPSG:4326",
                              "--point", "-82", "29"])
    check(code == 2 and "nosuchfile.gsb" in err and "RESULT" not in out,
          "a CRS that names a required grid this host lacks exits 2, not a "
          "clean 0 from a dropped datum step  <-- pinned defect")
    check(run_cli(base + ["--control", os.path.join(tmp, "absent.csv")])[0]
          == 2, "a control file that does not exist exits 2")
    bad = write("bad.csv", "sx,sy,tx,ty\n1,2,3\n")
    code, out, err = run_cli(base + ["--control", bad])
    check(code == 2 and "line 2" in err,
          "a control file with a short row exits 2 and names the line")
    code, out, err = run_cli(base + ["--point", "1e30", "1e30"])
    check(code == 2 and "no coordinate" in err,
          "a probe PROJ cannot transform exits 2 instead of passing")
    outside = write("outside.csv", "sx,sy,tx,ty\n500000,1500000,1,1\n"
                                   "1e30,1e30,1,1\n")
    code, out, err = run_cli(base + ["--point", "500000", "1500000",
                                     "--control", outside])
    check(code == 2 and "no coordinate for 1e+30, 1e+30" in err,
          "a control row PROJ cannot transform exits 2 instead of passing")

    # the switch pyproj already has: it never raises, and which value it
    # returns depends on the PROJ version
    default_x = pyproj.Transformer.from_crs(
        "EPSG:2237", "EPSG:2883", always_xy=True).transform(
            500000.0, 1500000.0)[0]
    best_x = pyproj.Transformer.from_crs(
        "EPSG:2237", "EPSG:2883", always_xy=True, only_best=True).transform(
            500000.0, 1500000.0)[0]
    check(math.isinf(best_x) or best_x == default_x,
          "pyproj only_best=True raises nothing here: it returns inf or the "
          "same fallback coordinate, depending on the PROJ version")
    gated = []
    with contextlib.suppress(pyproj.exceptions.ProjError):
        gated.append(pyproj.Transformer.from_crs(
            "EPSG:2237", "EPSG:2883", always_xy=True, only_best=True)
            .transform(500000.0, 1500000.0, errcheck=True)[0])
    check(gated == [] or gated == [default_x],
          "pyproj only_best=True with errcheck=True raises ProjError or "
          "returns the fallback coordinate, depending on the PROJ version")

    # ---- a fault in this tool is not a finding about the data
    real_run = globals()["_run"]

    def boom(argv):
        raise KeyError("probe")
    globals()["_run"] = boom
    try:
        code, out, err = run_cli(base)
    finally:
        globals()["_run"] = real_run
    check(code == 70 and "fault in the tool" in err,
          "an unexpected exception exits 70, never 1  <-- pinned defect")
    def boom_secret(argv):
        raise KeyError("https://u:SECRET4@h.invalid/x")
    globals()["_run"] = boom_secret
    try:
        code, out, err = run_cli(base)
    finally:
        globals()["_run"] = real_run
    check(code == 70 and "SECRET4" not in err and "https://***@h.invalid" in err,
          "an exit 70 message and traceback do not echo a credential  "
          "<-- pinned defect")

    # ---- the module and the harness
    spec = importlib.util.spec_from_file_location(
        "datumcheck_imported", os.path.abspath(__file__))
    imported = importlib.util.module_from_spec(spec)
    buf = io.StringIO()
    cache_before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        with contextlib.redirect_stdout(buf):
            spec.loader.exec_module(imported)
    finally:
        sys.dont_write_bytecode = cache_before
    check(buf.getvalue() == "" and callable(imported.is_null_op),
          "importing the module runs nothing and exposes the core")

    # ---- --arcpy, against a stand-in for arcpy
    class Moved(object):
        """A stand-in PointGeometry. Coordinates are target feet or degrees."""
        def __init__(self, point, ref):
            self.x, self.y, self.ref = point[0], point[1], ref

        def projectAs(self, ref, name=""):
            name = name or fake.env.geographicTransformations or ""
            if name not in shifts:
                raise ValueError(name)
            dx, dy = shifts[name if name != "PART" or self.x > 50 else ""]
            here = types.SimpleNamespace(X=self.x + dx, Y=self.y + dy)
            return types.SimpleNamespace(
                firstPoint=None if self.x > 1e9 else here)

        def angleAndDistanceTo(self, other, method):
            east, north = other.x - self.x, other.y - self.y
            return (math.degrees(math.atan2(east, north)),
                    math.hypot(east, north) * 100000.0)

    def reference(wkid):
        if wkid == 9:
            raise RuntimeError("unknown")
        return types.SimpleNamespace(
            wkid=wkid, metersPerUnit=METRES_PER_FTUS,
            type="Geographic" if wkid == 4269 else "Projected")

    def list_transformations(src, dst, extent):
        boxes.append(extent)
        return [] if src.wkid == dst.wkid else listing_of

    shifts = {"": (0.0, 0.0), "GRID": (30.0, 40.0), "ZERO": (0.0, 0.0),
              "PART": (30.0, 40.0)}
    listing_of, boxes = ["GRID", "ZERO", "ELSEWHERE", "D", "E", "SIXTH"], []
    fake = types.SimpleNamespace(
        env=types.SimpleNamespace(geographicTransformations="GRID"),
        SpatialReference=reference, Point=lambda x, y: (x, y),
        PointGeometry=Moved, ListTransformations=list_transformations,
        Extent=lambda *box, **ref: box)
    pair = ["--arcpy", "--from", "EPSG:26760", "--to", "2238"]
    here = ["--point", "10", "20"]
    sys.modules["arcpy"] = None
    try:
        code, out, err = run_cli(pair + here)
        check(code == EXIT_ERROR and "ArcGIS Pro's Python" in err,
              "--arcpy without arcpy exits 2 and names the Python it needs")
        sys.modules["arcpy"] = fake
        code, out, err = run_cli(pair + here)
        check(code == EXIT_NULL
              and "NULL SHIFT  1 point(s), with no transformation named" in out
              and "     50.00 ftUS  GRID\n" in out
              and "      0.00 ftUS  ZERO\n" in out,
              "projectAs with no transformation is a null shift, and the "
              "report gives the feet to the one arcpy lists  "
              "<-- pinned defect")
        check("not usable at these points  ELSEWHERE" in out
              and "lists 6 " in out and "SIXTH" not in out,
              "a listed transformation that fails there is named, and only "
              "the first five are compared")
        code, out, err = run_cli(pair + here + ["--transform", "GRID"])
        check(code == EXIT_OK and "OK  1 point(s), with GRID" in out
              and "     50.00 ftUS  no transformation\n" in out,
              "a named transformation that moves the point passes")
        code, out, err = run_cli(pair + here + ["--transform", "ZERO"])
        check(code == EXIT_NULL,
              "a named transformation that moves nothing is a null shift too"
              "  <-- pinned defect")
        there = ["--point", "90", "20", "--transform", "PART"]
        check(run_cli(pair + there)[0] == EXIT_OK
              and run_cli(pair + there + here)[0] == EXIT_NULL,
              "one point that a transformation leaves in place is enough to "
              "fail the run  <-- pinned defect")
        code, out, err = run_cli(pair + here + ["--transform", "TYPO"])
        check(code == EXIT_ERROR and "it lists: GRID, ZERO" in err,
              "a name arcpy refuses exits 2 and shows the names it lists")
        code, out, err = run_cli(["--arcpy", "--from", "2238", "--to", "2238"]
                                 + here)
        check(code == EXIT_OK and "lists no transformation" in out,
              "one datum on both sides is not a null shift")
        truth = write("arc.csv", "sx,sy,tx,ty\n10,20,40,60\n5,90,35,133\n")
        code, out, err = run_cli(pair + ["--control", truth, "--transform",
                                         "GRID", "--max-miss", "2"] + here)
        check(code == EXIT_MISS and "worst miss 3.00 ftUS" in out
              and "mean miss 1.50" in out and boxes[-1] == (5, 20, 10, 90),
              "control rows are scored through arcpy, and --max-miss gates "
              "them  <-- pinned defect")
        degrees = write("deg.csv", "sx,sy,tx,ty\n-82,29,-82,29.00001\n")
        code, out, err = run_cli(["--arcpy", "--from", "4267", "--to", "4269",
                                  "--control", degrees])
        check(code == EXIT_NULL and "worst miss 3.28 ftUS" in out,
              "a geographic target is measured on the ellipsoid, in feet")
        code, out, err = run_cli(["--arcpy", "--from", "4267", "--to", "4269",
                                  "--control", truth.replace("arc", "deg2")])
        check(code == EXIT_ERROR, "a control file that is not there exits 2")
        wrong = write("wrong.csv", "sx,sy,tx,ty\n-82,29,500000,900000\n")
        code, out, err = run_cli(["--arcpy", "--from", "4267", "--to", "4269",
                                  "--control", wrong])
        check(code == EXIT_ERROR and "control row 1" in err,
              "control values in feet for a target in degrees are refused")
        code, out, err = run_cli(pair + ["--point", "1e12", "0"])
        check(code == EXIT_ERROR and "could not project" in err,
              "a point arcpy cannot project exits 2")
        for bad in ("9", "EPSG:x", "+proj=longlat"):
            code, out, err = run_cli(["--arcpy", "--from", bad, "--to",
                                      "2238"] + here)
            check(code == EXIT_ERROR and "WKID" in err,
                  "--arcpy refuses the coordinate system %s" % bad)
        check(run_cli(pair)[0] == EXIT_USAGE
              and run_cli(pair + ["--emit-control", truth])[0] == EXIT_USAGE
              and run_cli(["--from", "1", "--to", "2", "--transform",
                           "GRID"])[0] == EXIT_USAGE,
              "--arcpy with no point, --arcpy with --emit-control and "
              "--transform without --arcpy are usage errors")
    finally:
        del sys.modules["arcpy"]

    seen = []
    real_body = globals()["_self_test"]

    def raising(path, user):
        seen.append(path)
        raise RuntimeError("probe")
    globals()["_self_test"] = raising
    try:
        try:
            self_test()
        except RuntimeError:
            seen.append("raised")
    finally:
        globals()["_self_test"] = real_body
    check(len(seen) == 2 and seen[1] == "raised"
          and not os.path.exists(seen[0])
          and os.environ.get("PROJ_USER_WRITABLE_DIRECTORY") == user_dir,
          "a self-test that raises still removes its temp directory and "
          "restores the environment  <-- pinned defect")

    quiet = sys.stdout
    sys.stdout = io.StringIO()
    mark = len(failed)
    try:
        check(False, "probe: a false condition must be recorded as a failure")
        raises(lambda: None, "probe: a call that raises nothing must fail")
        raises(lambda: [][0], "probe: the wrong exception must fail")
    finally:
        sys.stdout = quiet
    probe = failed[mark:]
    del failed[mark:]
    check(len(probe) == 3,
          "check() and raises() really do record a failure  <-- pinned defect")

    def summary_footer(passed_count, failures):
        print("-" * 68)
        total = passed_count + len(failures)
        if failures:
            print("%d assertions, %d failed" % (total, len(failures)))
            for name in failures:
                print("  FAILED: %s" % name)
            return 1
        print("%d assertions, 0 failed" % total)
        return 0

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        red = summary_footer(1, ["probe one", "probe two"])
    check(red == 1 and "3 assertions, 2 failed" in buf.getvalue()
          and "  FAILED: probe two" in buf.getvalue(),
          "the footer reports failures by count and by name, and exits 1"
          "  <-- pinned defect")

    return summary_footer(passed[0], failed)


if __name__ == "__main__":
    sys.exit(main())
