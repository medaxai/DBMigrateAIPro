"""Oracle Spatial (SDO_*) → PostGIS, for SQL in views and PL/SQL bodies.

SDO_GEOMETRY columns become PostGIS ``geometry`` (SRID 4326 by default, see
core/type_mapper.py). Oracle measures geodetic (lon/lat) data on the
ellipsoid and in metres unless a ``unit=`` is given; PostGIS does that on the
``geography`` type, so measurements cast to geography and divide by the unit.

Covered:
  * constructors: SDO_GEOMETRY(gtype, srid, SDO_POINT_TYPE(x, y, z), NULL, NULL)
    and SDO_GEOMETRY(gtype, srid, NULL, SDO_ELEM_INFO_ARRAY(...),
    SDO_ORDINATE_ARRAY(...)) for points, lines, polygons and rectangles
  * SDO_GEOM.SDO_DISTANCE / SDO_AREA / SDO_LENGTH / SDO_BUFFER / SDO_CENTROID /
    SDO_INTERSECTION / SDO_UNION / SDO_DIFFERENCE / SDO_XOR / SDO_MBR /
    SDO_CONVEXHULL / RELATE / VALIDATE_GEOMETRY_WITH_CONTEXT
  * operators: SDO_RELATE(a, b, 'mask=...') = 'TRUE', SDO_ANYINTERACT / SDO_INSIDE /
    SDO_CONTAINS / ... = 'TRUE', SDO_WITHIN_DISTANCE(a, b, 'distance=n unit=u') = 'TRUE'
  * SDO_UTIL.TO_WKTGEOMETRY / FROM_WKTGEOMETRY / TO_GEOJSON / FROM_GEOJSON /
    TO_WKBGEOMETRY / FROM_WKBGEOMETRY, SDO_CS.TRANSFORM
  * g.SDO_POINT.X / .Y / .Z, g.SDO_SRID, g.SDO_GTYPE
SDO_NN (nearest neighbour) is reported: it becomes ORDER BY a <-> b LIMIT n.
"""

from __future__ import annotations

import re

# metres per Oracle unit name (SDO_UNITS_OF_MEASURE)
_UNITS = {
    "M": 1.0, "METER": 1.0, "METRE": 1.0, "KM": 1000.0, "KILOMETER": 1000.0, "KILOMETRE": 1000.0,
    "CM": 0.01, "MM": 0.001, "MILE": 1609.344, "MILES": 1609.344, "NAUT_MILE": 1852.0,
    "FOOT": 0.3048, "FEET": 0.3048, "FT": 0.3048, "YARD": 0.9144, "INCH": 0.0254,
}
_AREA_UNITS = {"SQ_" + k: v * v for k, v in _UNITS.items()}

_RELATE = {
    "ANYINTERACT": "ST_Intersects", "INSIDE": "ST_Within", "CONTAINS": "ST_Contains",
    "COVERS": "ST_Covers", "COVEREDBY": "ST_CoveredBy", "TOUCH": "ST_Touches",
    "OVERLAPBDYINTERSECT": "ST_Overlaps", "OVERLAPBDYDISJOINT": "ST_Overlaps",
    "EQUAL": "ST_Equals", "DISJOINT": "ST_Disjoint", "ON": "ST_CoveredBy",
}
_BINARY = {
    "SDO_INTERSECTION": "ST_Intersection", "SDO_UNION": "ST_Union",
    "SDO_DIFFERENCE": "ST_Difference", "SDO_XOR": "ST_SymDifference",
}
_UNARY = {"SDO_CENTROID": "ST_Centroid", "SDO_MBR": "ST_Envelope", "SDO_CONVEXHULL": "ST_ConvexHull",
          "SDO_POINTONSURFACE": "ST_PointOnSurface"}
_UTIL = {
    "TO_WKTGEOMETRY": "ST_AsText", "FROM_WKTGEOMETRY": "ST_GeomFromText",
    "TO_GEOJSON": "ST_AsGeoJSON", "FROM_GEOJSON": "ST_GeomFromGeoJSON",
    "TO_WKBGEOMETRY": "ST_AsBinary", "FROM_WKBGEOMETRY": "ST_GeomFromWKB",
}
_OWNER = r"(?:MDSYS\s*\.\s*)?"


def _blank(src: str) -> str:
    """Literals and comments blanked (same length) so matches skip them."""
    out, i, n = list(src), 0, len(src)
    while i < n:
        c = src[i]
        if c == "'":
            j = i + 1
            while j < n:
                if src[j] == "'" and j + 1 < n and src[j + 1] == "'":
                    j += 2
                    continue
                if src[j] == "'":
                    break
                j += 1
            for k in range(i + 1, min(j, n)):
                out[k] = " "
            i = j + 1
        elif src.startswith("--", i):
            j = src.find("\n", i)
            j = n if j == -1 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                out[k] = " " if src[k] != "\n" else "\n"
            i = j
        else:
            i += 1
    return "".join(out)


def _close(masked: str, open_pos: int) -> int:
    depth = 0
    for i in range(open_pos, len(masked)):
        if masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split(text: str) -> list[str]:
    masked, parts, depth, start = _blank(text), [], 0, 0
    for i, ch in enumerate(masked):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return parts


def _params(lit: str) -> dict[str, str]:
    """'distance=10 unit=KM' → {'DISTANCE': '10', 'UNIT': 'KM'}"""
    s = lit.strip()
    if not (s.startswith("'") and s.endswith("'")):
        return {}
    return {k.upper(): v for k, v in re.findall(r"(\w+)\s*=\s*([^\s,]+)", s[1:-1])}


def _num(x: str) -> str:
    return x if re.fullmatch(r"-?\d+(?:\.\d+)?", x.strip()) else f"({x})"


def _scale(expr: str, unit: str | None, area: bool = False) -> str:
    if not unit:
        return expr
    f = (_AREA_UNITS if area else _UNITS).get(unit.upper())
    if f is None or f == 1.0:
        return expr
    return f"({expr} / {_lit(f)})"


def _lit(f: float) -> str:
    """A plain decimal (no exponent) for SQL."""
    return ("%.6f" % f).rstrip("0").rstrip(".")


def _geog(g: str) -> str:
    return f"({g})::geography"


def _constructor(args: list[str]) -> str | None:
    """SDO_GEOMETRY(...) arguments → a PostGIS expression, or None."""
    if len(args) != 5:
        return None
    gtype, srid, point, elem, ords = args
    srid = "0" if srid.strip().upper() == "NULL" else srid.strip()
    pm = re.match(rf"(?is)^{_OWNER}SDO_POINT_TYPE\s*\((.*)\)$", point.strip())
    if pm and elem.strip().upper() == "NULL":
        xyz = _split(pm.group(1))
        if len(xyz) == 3 and xyz[2].strip().upper() != "NULL":
            return f"ST_SetSRID(ST_MakePoint({xyz[0]}, {xyz[1]}, {xyz[2]}), {srid})"
        return f"ST_SetSRID(ST_MakePoint({xyz[0]}, {xyz[1]}), {srid})"
    em = re.match(rf"(?is)^{_OWNER}SDO_ELEM_INFO_ARRAY\s*\((.*)\)$", elem.strip())
    om = re.match(rf"(?is)^{_OWNER}SDO_ORDINATE_ARRAY\s*\((.*)\)$", ords.strip())
    if not (em and om):
        return None
    info = [x.strip() for x in _split(em.group(1))]
    vals = [x.strip() for x in _split(om.group(1))]
    if len(info) != 3 or not all(re.fullmatch(r"\d+", x) for x in info):
        return None   # multi-element geometries: not converted
    dims = int(gtype.strip()[0]) if re.fullmatch(r"\d{4}", gtype.strip()) else 2
    if dims not in (2, 3) or len(vals) % dims:
        return None
    pts = [vals[i:i + dims] for i in range(0, len(vals), dims)]
    literal = all(re.fullmatch(r"-?\d+(?:\.\d+)?", v) for v in vals)
    _, etype, interp = (int(x) for x in info)

    def make(p):
        return f"ST_MakePoint({', '.join(p)})"

    if etype == 1:
        return f"ST_SetSRID({make(pts[0])}, {srid})"
    if etype == 2 and interp == 1:
        if literal:
            wkt = "LINESTRING(" + ", ".join(" ".join(p) for p in pts) + ")"
            return f"ST_GeomFromText('{wkt}', {srid})"
        return f"ST_SetSRID(ST_MakeLine(ARRAY[{', '.join(make(p) for p in pts)}]), {srid})"
    if etype in (1003, 2003) and interp == 3 and len(pts) == 2:   # optimized rectangle
        (x1, y1, *_), (x2, y2, *_) = pts
        return f"ST_MakeEnvelope({x1}, {y1}, {x2}, {y2}, {srid})"
    if etype in (1003, 2003) and interp == 1:
        if literal:
            wkt = "POLYGON((" + ", ".join(" ".join(p) for p in pts) + "))"
            return f"ST_GeomFromText('{wkt}', {srid})"
        return f"ST_SetSRID(ST_MakePolygon(ST_MakeLine(ARRAY[{', '.join(make(p) for p in pts)}])), {srid})"
    return None


def convert_spatial(src: str, warnings: list[str] | None = None) -> str:
    """Rewrite Oracle Spatial calls in a SQL or PL/SQL text for PostGIS."""
    if "SDO" not in src.upper():
        return src
    warnings = warnings if warnings is not None else []
    notes: set[str] = set()
    changed = True
    # innermost first: repeat until nothing is left to rewrite
    while changed:
        changed = False
        masked = _blank(src)
        calls = list(re.finditer(
            rf"(?i)(?<![\w$#.])({_OWNER})(SDO_GEOM\s*\.\s*\w+|SDO_UTIL\s*\.\s*\w+|SDO_CS\s*\.\s*TRANSFORM|"
            r"SDO_GEOMETRY|SDO_RELATE|SDO_WITHIN_DISTANCE|SDO_NN|SDO_ANYINTERACT|SDO_INSIDE|SDO_CONTAINS|"
            r"SDO_COVERS|SDO_COVEREDBY|SDO_TOUCH|SDO_OVERLAPBDYINTERSECT|SDO_OVERLAPBDYDISJOINT|SDO_EQUAL|"
            r"SDO_ON|SDO_OVERLAPS)\s*\(", masked))
        for m in reversed(calls):
            close = _close(masked, m.end() - 1)
            if close == -1:
                continue
            inner = src[m.end():close]
            name = re.sub(r"\s+", "", m.group(2)).upper()
            args = _split(inner)
            end = close + 1
            # operators are written  OP(...) = 'TRUE'
            tail = re.match(r"\s*=\s*'TRUE'", src[end:], re.I)
            new = None
            if name == "SDO_GEOMETRY":
                new = _constructor(args)
                if new is None:
                    notes.add("SDO_GEOMETRY constructor with several elements or non-literal element info: "
                              "build it with ST_GeomFromText / ST_Collect by hand")
            elif name.startswith("SDO_GEOM."):
                fn = name.split(".", 1)[1]
                unit = None
                if args and _params(args[-1]).get("UNIT"):
                    unit = _params(args[-1])["UNIT"]
                if fn == "SDO_DISTANCE" and len(args) >= 3:
                    new = _scale(f"ST_Distance({_geog(args[0])}, {_geog(args[1])})", unit)
                elif fn == "SDO_AREA" and len(args) >= 2:
                    new = _scale(f"ST_Area({_geog(args[0])})", unit, area=True)
                elif fn == "SDO_LENGTH" and len(args) >= 2:
                    new = _scale(f"ST_Length({_geog(args[0])})", unit)
                elif fn == "SDO_BUFFER" and len(args) >= 3:
                    f = _UNITS.get((unit or "M").upper(), 1.0)
                    dist = _num(args[1]) if f == 1.0 else f"{_num(args[1])} * {_lit(f)}"
                    new = f"(ST_Buffer({_geog(args[0])}, {dist}))::geometry"
                elif fn in _UNARY and args:
                    new = f"{_UNARY[fn]}({args[0]})"
                elif fn in _BINARY and len(args) >= 2:
                    new = f"{_BINARY[fn]}({args[0]}, {args[1]})"
                elif fn == "VALIDATE_GEOMETRY_WITH_CONTEXT" and args:
                    new = f"(CASE WHEN ST_IsValid({args[0]}) THEN 'TRUE' ELSE ST_IsValidReason({args[0]}) END)"
                elif fn == "RELATE" and len(args) >= 3:
                    mask = args[1].strip().strip("'").upper()
                    if mask in _RELATE:
                        new = (f"(CASE WHEN {_RELATE[mask]}({args[0]}, {args[-2] if len(args) == 4 else args[2]}) "
                               f"THEN '{mask}' ELSE 'FALSE' END)")
            elif name.startswith("SDO_UTIL."):
                fn = name.split(".", 1)[1]
                if fn in _UTIL and args:
                    new = f"{_UTIL[fn]}({', '.join(args)})"
            elif name == "SDO_CS.TRANSFORM" and len(args) >= 2:
                new = f"ST_Transform({args[0]}, {args[-1]})"
            elif tail and name == "SDO_RELATE" and len(args) == 3:
                masks = (_params(args[2]).get("MASK") or "ANYINTERACT").upper().split("+")
                if all(x in _RELATE for x in masks):
                    ors = [f"{_RELATE[x]}({args[0]}, {args[1]})" for x in masks]
                    new = ors[0] if len(ors) == 1 else "(" + " OR ".join(ors) + ")"
                    end += tail.end()
            elif tail and name == "SDO_WITHIN_DISTANCE" and len(args) == 3:
                p = _params(args[2])
                if "DISTANCE" in p:
                    f = _UNITS.get(p.get("UNIT", "M").upper(), 1.0)
                    dist = p["DISTANCE"] if f == 1.0 else f"{p['DISTANCE']} * {_lit(f)}"
                    new = f"ST_DWithin({_geog(args[0])}, {_geog(args[1])}, {dist})"
                    end += tail.end()
            elif tail and name[4:] in _RELATE and len(args) >= 2:
                new = f"{_RELATE[name[4:]]}({args[0]}, {args[1]})"
                end += tail.end()
            elif name == "SDO_OVERLAPS" and tail and len(args) >= 2:
                new = f"ST_Overlaps({args[0]}, {args[1]})"
                end += tail.end()
            elif name == "SDO_NN":
                notes.add("SDO_NN (nearest neighbour): rewrite as ORDER BY geom <-> point LIMIT n "
                          "(the GiST index serves it)")
            if new is not None:
                src = src[:m.start()] + new + src[end:]
                changed = True
                notes.add("Oracle Spatial → PostGIS: measurements run on geography (metres on the WGS84 "
                          "ellipsoid, as Oracle does for SRID 4326) and divide by the unit= given")
                break   # positions changed: scan again (calls later in the text went first)
    # attribute access on a geometry
    src = re.sub(r"(?i)([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*SDO_POINT\s*\.\s*([XYZ])\b",
                 lambda m: f"ST_{m.group(2).upper()}({m.group(1)})", src)
    src = re.sub(r"(?i)([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*SDO_SRID\b",
                 lambda m: f"ST_SRID({m.group(1)})", src)
    src = re.sub(r"(?i)([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*SDO_GTYPE\b",
                 lambda m: f"(ST_NDims({m.group(1)}) * 1000 + CASE GeometryType({m.group(1)}) "
                           f"WHEN 'POINT' THEN 1 WHEN 'LINESTRING' THEN 2 WHEN 'POLYGON' THEN 3 "
                           f"WHEN 'GEOMETRYCOLLECTION' THEN 4 WHEN 'MULTIPOINT' THEN 5 "
                           f"WHEN 'MULTILINESTRING' THEN 6 WHEN 'MULTIPOLYGON' THEN 7 ELSE 0 END)", src)
    warnings.extend(sorted(notes - set(warnings)))
    return src
