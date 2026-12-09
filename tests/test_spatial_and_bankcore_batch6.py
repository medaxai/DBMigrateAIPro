"""BANKCORE batch 6 — found once PostGIS was installed: Oracle Spatial calls,
IS JSON (STRICT) checks, and attributes of object-type columns in views and
indexes. Text-level tests; the PostGIS results (distances, areas) were checked
live against PostGIS 3.7 when the mapping was written."""

from schema.metadata_migrator import MetadataMigrator
from schema.spatial_map import convert_spatial
from schema.transpiler import PLSQLTranspiler
from schema.type_converter import build_catalog

PT = "MDSYS.SDO_GEOMETRY(2001, 4326, MDSYS.SDO_POINT_TYPE(p_lon, p_lat, NULL), NULL, NULL)"


def test_point_constructor():
    assert convert_spatial(f"v := {PT};") == "v := ST_SetSRID(ST_MakePoint(p_lon, p_lat), 4326);"


def test_point_constructor_3d():
    out = convert_spatial("SDO_GEOMETRY(3001, 4326, SDO_POINT_TYPE(1, 2, 3), NULL, NULL)")
    assert out == "ST_SetSRID(ST_MakePoint(1, 2, 3), 4326)"


def test_polygon_line_and_rectangle_constructors():
    poly = convert_spatial("SDO_GEOMETRY(2003, 4326, NULL, SDO_ELEM_INFO_ARRAY(1,1003,1), "
                           "SDO_ORDINATE_ARRAY(0,0, 1,0, 1,1, 0,0))")
    assert poly == "ST_GeomFromText('POLYGON((0 0, 1 0, 1 1, 0 0))', 4326)"
    line = convert_spatial("SDO_GEOMETRY(2002, 4326, NULL, SDO_ELEM_INFO_ARRAY(1,2,1), SDO_ORDINATE_ARRAY(0,0, 1,0))")
    assert line == "ST_GeomFromText('LINESTRING(0 0, 1 0)', 4326)"
    rect = convert_spatial("SDO_GEOMETRY(2003, 4326, NULL, SDO_ELEM_INFO_ARRAY(1,1003,3), SDO_ORDINATE_ARRAY(70,10,80,20))")
    assert rect == "ST_MakeEnvelope(70, 10, 80, 20, 4326)"


def test_sdo_distance_with_unit_runs_on_geography():
    out = convert_spatial("SDO_GEOM.SDO_DISTANCE(b1.location, b2.location, 0.005, 'unit=KM')")
    assert out == "(ST_Distance((b1.location)::geography, (b2.location)::geography) / 1000)"
    assert convert_spatial("SDO_GEOM.SDO_DISTANCE(a, b, 0.5)") == \
        "ST_Distance((a)::geography, (b)::geography)"


def test_area_length_buffer():
    assert convert_spatial("SDO_GEOM.SDO_AREA(g, 0.005, 'unit=SQ_KM')") == "(ST_Area((g)::geography) / 1000000)"
    assert convert_spatial("SDO_GEOM.SDO_LENGTH(g, 0.005, 'unit=MILE')") == "(ST_Length((g)::geography) / 1609.344)"
    assert convert_spatial("SDO_GEOM.SDO_BUFFER(g, 2, 0.005, 'unit=KM')") == \
        "(ST_Buffer((g)::geography, 2 * 1000))::geometry"


def test_relate_and_within_distance_operators():
    assert convert_spatial("WHERE SDO_RELATE(a.geom, b.geom, 'mask=ANYINTERACT') = 'TRUE'") == \
        "WHERE ST_Intersects(a.geom, b.geom)"
    assert convert_spatial("WHERE SDO_RELATE(a, b, 'mask=INSIDE+COVEREDBY') = 'TRUE'") == \
        "WHERE (ST_Within(a, b) OR ST_CoveredBy(a, b))"
    assert convert_spatial("WHERE SDO_WITHIN_DISTANCE(m.location, :p, 'distance=5 unit=KM') = 'TRUE'") == \
        "WHERE ST_DWithin((m.location)::geography, (:p)::geography, 5 * 1000)"
    assert convert_spatial("WHERE SDO_ANYINTERACT(a, b) = 'TRUE'") == "WHERE ST_Intersects(a, b)"


def test_util_transform_and_attributes():
    assert convert_spatial("SDO_UTIL.TO_WKTGEOMETRY(g)") == "ST_AsText(g)"
    assert convert_spatial("SDO_UTIL.FROM_WKTGEOMETRY('POINT(1 2)')") == "ST_GeomFromText('POINT(1 2)')"
    assert convert_spatial("SDO_CS.TRANSFORM(g, 3857)") == "ST_Transform(g, 3857)"
    assert convert_spatial("b.location.SDO_POINT.X, b.location.sdo_point.y, b.location.SDO_SRID") == \
        "ST_X(b.location), ST_Y(b.location), ST_SRID(b.location)"


def test_nested_calls_and_literals():
    out = convert_spatial(f"SDO_GEOM.SDO_DISTANCE({PT}, b.location, 0.005, 'unit=KM')")
    assert out == ("(ST_Distance((ST_SetSRID(ST_MakePoint(p_lon, p_lat), 4326))::geography, "
                   "(b.location)::geography) / 1000)")
    # inside a string literal: untouched
    assert convert_spatial("msg := 'SDO_GEOM.SDO_DISTANCE(a, b, 1)';") == "msg := 'SDO_GEOM.SDO_DISTANCE(a, b, 1)';"


def test_sdo_nn_reported():
    w = []
    convert_spatial("WHERE SDO_NN(m.location, :p, 'sdo_num_res=5') = 'TRUE'", w)
    assert any("SDO_NN" in x for x in w)


def test_view_and_routine_bodies_use_the_mapping():
    sql = ("SELECT b1.branch_code, SDO_GEOM.SDO_DISTANCE(b1.location, b2.location, 0.005, 'unit=KM') AS d "
           "FROM branch b1 JOIN branch b2 ON b2.branch_id <> b1.branch_id")
    out = PLSQLTranspiler().convert_query(sql).converted
    assert "ST_Distance((b1.location)::geography, (b2.location)::geography) / 1000" in out
    body = (f"CREATE OR REPLACE PROCEDURE p(p_lat NUMBER, p_lon NUMBER) IS BEGIN "
            f"UPDATE t SET g = CASE WHEN p_lat IS NOT NULL THEN {PT} END; END;")
    out = PLSQLTranspiler().transpile(body).converted
    assert "ST_SetSRID(ST_MakePoint(p_lon, p_lat), 4326)" in out and "SDO_" not in out


# ── IS JSON (STRICT) ────────────────────────────────────────────────────────

def test_is_json_options():
    f = MetadataMigrator._is_json_predicate
    assert f("j_json_text IS JSON (STRICT)") == "j_json_text IS JSON"
    assert f("j IS JSON STRICT WITH UNIQUE KEYS") == "j IS JSON WITH UNIQUE KEYS"
    assert f("j IS JSON FORMAT JSON (LAX) (WITH UNIQUE KEYS)") == "j IS JSON WITH UNIQUE KEYS"
    assert f("(j IS JSON) AND k IS NOT JSON") == "(j IS JSON) AND k IS NOT JSON"


def test_is_json_in_view():
    out = PLSQLTranspiler().convert_query("SELECT id FROM t WHERE doc IS JSON (STRICT)").converted
    assert "IS JSON" in out and "STRICT" not in out


# ── object-type column attributes ───────────────────────────────────────────

ADDR = build_catalog({"ADDRESS_T": {"TYPE": "TYPE address_t AS OBJECT (city VARCHAR2(60), country_code CHAR(2))"}})


def test_object_column_attribute_in_view():
    t = PLSQLTranspiler(type_catalog=ADDR)
    out = t.convert_query("SELECT p.home_address.city AS home_city, p.home_address.country_code "
                          "FROM customer c JOIN party p ON p.party_id = c.party_id").converted
    assert "(p.home_address).city AS home_city" in out
    assert "(p.home_address).country_code" in out


def test_three_part_name_without_alias_or_attribute_untouched():
    t = PLSQLTranspiler(type_catalog=ADDR)
    # schema.table.column (no alias "bankcore") and a non-attribute stay as written
    out = t.convert_query("SELECT bankcore.party.city, p.x.y FROM party p").converted
    assert "bankcore.party.city" in out and "(p.x).y" not in out


def test_index_on_object_attributes_is_created():
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.src_db, m.tgt_db = "oracle", "postgres"
    m._tgt_name = lambda n: n.lower()
    assert m._index_expr('("HOME_ADDRESS")."CITY"') == '(("home_address")."city")'

