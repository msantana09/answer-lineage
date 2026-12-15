import pytest
import sqlglot
from sqlglot import exp

from answer_lineage.calls import (
    Call,
    Extraction,
    Profile,
    Refused,
    Schema,
    check_statement,
    executed_sql,
    extract_calls,
)

SCHEMA = Schema(
    catalog="main",
    schema="dataset",
    tables={
        **{
            table: dict.fromkeys(columns, "STRING")
            for table, columns in {
                "mdrfoi": (
                    "MDR_REPORT_KEY",
                    "DATE_RECEIVED",
                    "DATE_OF_EVENT",
                    "EVENT_TYPE",
                    "REPORT_SOURCE_CODE",
                ),
                "device": ("MDR_REPORT_KEY", "DEVICE_REPORT_PRODUCT_CODE", "BRAND_NAME"),
                "patient": (
                    "MDR_REPORT_KEY",
                    "PATIENT_SEQUENCE_NUMBER",
                    "SEQUENCE_NUMBER_OUTCOME",
                ),
                "foitext": ("MDR_REPORT_KEY", "TEXT_TYPE_CODE", "FOI_TEXT"),
                "foidevproblem": ("MDR_REPORT_KEY", "DEVICE_PROBLEM_CODE"),
                "patientproblemcode": ("MDR_REPORT_KEY", "PATIENT_SEQUENCE_NO", "PROBLEM_CODE"),
            }.items()
        },
        "flights": {
            "FlightDate": "DATE",
            "Cancelled": "INT",
            "Origin": "STRING",
            "OriginAirportID": "INT",
        },
        "airports": {"code": "STRING", "description": "STRING"},
        "airport_ids": {"code": "INT", "description": "STRING"},
    },
)

PROFILE = Profile(
    dates=frozenset({"mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_OF_EVENT", "flights.FlightDate"}),
    coded=frozenset(
        {
            "mdrfoi.EVENT_TYPE",
            "mdrfoi.REPORT_SOURCE_CODE",
            "foitext.TEXT_TYPE_CODE",
            "foidevproblem.DEVICE_PROBLEM_CODE",
            "flights.Cancelled",
        }
    ),
    unique=frozenset({"mdrfoi.MDR_REPORT_KEY", "airports.code", "airport_ids.code"}),
    always_one=frozenset(),
)


def filter_(sql: str, *columns: str) -> Call:
    return Call("filter", columns, sql)


def code(column: str, value: str) -> Call:
    return Call("code meaning", (column,), f"'{value}'", value=value)


def computed_code(column: str, sql: str) -> Call:
    return Call("code meaning", (column,), sql)


def join(
    sql: str,
    *columns: str,
    join_type: str = "inner",
    equated: tuple[tuple[str, str], ...] | None = None,
) -> Call:
    """A join call; one on two columns equates them unless `equated` says otherwise."""
    if equated is None:
        equated = ((columns[0], columns[1]),) if len(columns) == 2 else ()
    return Call("join", columns, sql, join_type=join_type, equated=equated)


def date(sql: str, *columns: str) -> Call:
    return Call("date", columns, sql)


def counting(sql: str, *columns: str, fanned_out: bool, tables: tuple[str, ...]) -> Call:
    return Call("counting", columns, sql, fanned_out=fanned_out, tables=tables)


def count_rows(*tables: str, fanned_out: bool) -> Call:
    return counting("COUNT(*)", fanned_out=fanned_out, tables=tables)


COUNT_ROWS = count_rows("mdrfoi", fanned_out=False)
REPORT_KEY_JOIN = join(
    "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
    "device.MDR_REPORT_KEY",
    "mdrfoi.MDR_REPORT_KEY",
)

SAME_DAY_REPORTS = [
    filter_("mdrfoi.MDR_REPORT_KEY = '1234'", "mdrfoi.MDR_REPORT_KEY"),
    join("a.DATE_RECEIVED = b.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"),
    join(
        "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
        "device.MDR_REPORT_KEY",
        "mdrfoi.MDR_REPORT_KEY",
    ),
    date("a.DATE_RECEIVED = b.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"),
    count_rows("mdrfoi", fanned_out=True),
]

ALLOWED = [
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE REPORT_SOURCE_CODE = 'M'",
        [
            filter_("mdrfoi.REPORT_SOURCE_CODE = 'M'", "mdrfoi.REPORT_SOURCE_CODE"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            COUNT_ROWS,
        ],
        [],
        id="coded filter",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE (EVENT_TYPE = 'D' OR EVENT_TYPE = 'IN') "
        "AND REPORT_SOURCE_CODE NOT IN ('P', 'U') AND startswith(DATE_RECEIVED, '01')",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D' OR mdrfoi.EVENT_TYPE = 'IN'", "mdrfoi.EVENT_TYPE"),
            filter_("NOT mdrfoi.REPORT_SOURCE_CODE IN ('P', 'U')", "mdrfoi.REPORT_SOURCE_CODE"),
            filter_("STARTSWITH(mdrfoi.DATE_RECEIVED, '01')", "mdrfoi.DATE_RECEIVED"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            code("mdrfoi.REPORT_SOURCE_CODE", "P"),
            code("mdrfoi.REPORT_SOURCE_CODE", "U"),
            date("STARTSWITH(mdrfoi.DATE_RECEIVED, '01')", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="ANDs split, an OR kept whole",
    ),
    pytest.param(
        "select event_type, count(*) from Dataset.MDRFOI where event_type in ('D', 'IN') "
        "group by event_type",
        [
            filter_("mdrfoi.EVENT_TYPE IN ('D', 'IN')", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="lower-case identifiers",
    ),
    pytest.param(
        "WITH deaths AS (SELECT MDR_REPORT_KEY AS report, DATE_RECEIVED AS received "
        "FROM mdrfoi WHERE EVENT_TYPE = 'D') "
        "SELECT substr(received, 7, 4) AS yr, count(*) AS reports FROM deaths GROUP BY 1",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="CTE and substr",
    ),
    pytest.param(
        "WITH mdrfoi AS (SELECT * FROM mdrfoi WHERE EVENT_TYPE = 'D') "
        "SELECT count(*) AS deaths FROM mdrfoi",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="CTE named like the table it reads",
    ),
    pytest.param(
        "SELECT d.BRAND_NAME, count(*) AS reports "
        "FROM (SELECT MDR_REPORT_KEY, BRAND_NAME FROM device "
        "WHERE DEVICE_REPORT_PRODUCT_CODE = 'FRN') AS d "
        "WHERE d.MDR_REPORT_KEY IN "
        "(SELECT MDR_REPORT_KEY FROM foidevproblem WHERE DEVICE_PROBLEM_CODE = '2993') "
        "GROUP BY d.BRAND_NAME",
        [
            filter_(
                "device.DEVICE_REPORT_PRODUCT_CODE = 'FRN'", "device.DEVICE_REPORT_PRODUCT_CODE"
            ),
            filter_(
                "foidevproblem.DEVICE_PROBLEM_CODE = '2993'", "foidevproblem.DEVICE_PROBLEM_CODE"
            ),
            filter_(
                "device.MDR_REPORT_KEY IN (SELECT foidevproblem.MDR_REPORT_KEY "
                "FROM foidevproblem "
                "WHERE foidevproblem.DEVICE_PROBLEM_CODE = '2993')",
                "device.MDR_REPORT_KEY",
                "foidevproblem.DEVICE_PROBLEM_CODE",
                "foidevproblem.MDR_REPORT_KEY",
            ),
            code("foidevproblem.DEVICE_PROBLEM_CODE", "2993"),
            count_rows("device", fanned_out=False),
        ],
        [],
        id="subqueries",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY, DATE_RECEIVED FROM mdrfoi "
        "QUALIFY row_number() OVER (PARTITION BY MDR_REPORT_KEY ORDER BY DATE_RECEIVED DESC) = 1",
        [
            filter_(
                "ROW_NUMBER() OVER (PARTITION BY mdrfoi.MDR_REPORT_KEY "
                "ORDER BY mdrfoi.DATE_RECEIVED DESC) = 1",
                "mdrfoi.DATE_RECEIVED",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"),
        ],
        [],
        id="QUALIFY",
    ),
    pytest.param(
        "SELECT word, count(*) AS mentions FROM foitext "
        "LATERAL VIEW explode(split(lower(FOI_TEXT), ' ')) words AS word "
        "WHERE TEXT_TYPE_CODE = 'D' GROUP BY word",
        [
            filter_("foitext.TEXT_TYPE_CODE = 'D'", "foitext.TEXT_TYPE_CODE"),
            code("foitext.TEXT_TYPE_CODE", "D"),
            count_rows("foitext", fanned_out=True),
        ],
        [],
        id="LATERAL VIEW explode",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM foitext "
        "WHERE size(filter(split(lower(FOI_TEXT), ' '), w -> w = 'fire')) > 0",
        [
            filter_(
                "SIZE(FILTER(SPLIT(LOWER(foitext.FOI_TEXT), ' '), w -> w = 'fire')) > 0",
                "foitext.FOI_TEXT",
            ),
            count_rows("foitext", fanned_out=False),
        ],
        [],
        id="lambda in filter()",
    ),
    pytest.param(
        "SELECT u.received, count(*) AS reports FROM "
        "(SELECT DATE_RECEIVED AS received FROM mdrfoi "
        "UNION ALL SELECT DATE_OF_EVENT FROM mdrfoi) AS u GROUP BY u.received",
        [
            date("u.received", "mdrfoi.DATE_OF_EVENT", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="two date columns through a UNION",
    ),
    pytest.param(
        "SELECT FOI_TEXT:source AS source FROM foitext WHERE FOI_TEXT:source.kind = 'device'",
        [filter_("foitext.FOI_TEXT:source.kind = 'device'", "foitext.FOI_TEXT")],
        [],
        id="colon path",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE to_date(DATE_OF_EVENT, 'MM/dd/yyyy') >= '2026-01-01'",
        [
            filter_(
                "TO_DATE(mdrfoi.DATE_OF_EVENT, 'MM/dd/yyyy') >= '2026-01-01'",
                "mdrfoi.DATE_OF_EVENT",
            ),
            date("TO_DATE(mdrfoi.DATE_OF_EVENT, 'MM/dd/yyyy')", "mdrfoi.DATE_OF_EVENT"),
            COUNT_ROWS,
        ],
        [],
        id="date by to_date",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE DATE_RECEIVED LIKE '%/2026'",
        [
            filter_("mdrfoi.DATE_RECEIVED LIKE '%/2026'", "mdrfoi.DATE_RECEIVED"),
            date("mdrfoi.DATE_RECEIVED LIKE '%/2026'", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="date by LIKE",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE DATE_RECEIVED BETWEEN '01/01/2026' AND '12/31/2026'",
        [
            filter_(
                "mdrfoi.DATE_RECEIVED BETWEEN '01/01/2026' AND '12/31/2026'",
                "mdrfoi.DATE_RECEIVED",
            ),
            date(
                "mdrfoi.DATE_RECEIVED BETWEEN '01/01/2026' AND '12/31/2026'",
                "mdrfoi.DATE_RECEIVED",
            ),
            COUNT_ROWS,
        ],
        [],
        id="date by alphabetical range",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi AS m "
        "JOIN device AS d ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY WHERE m.EVENT_TYPE = 'D'",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            REPORT_KEY_JOIN,
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="COUNT(*) fanned out by a join",
    ),
    pytest.param(
        "SELECT count(DISTINCT m.MDR_REPORT_KEY) AS reports FROM mdrfoi AS m "
        "JOIN device AS d ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            REPORT_KEY_JOIN,
            counting(
                "COUNT(DISTINCT mdrfoi.MDR_REPORT_KEY)",
                "mdrfoi.MDR_REPORT_KEY",
                fanned_out=True,
                tables=("device", "mdrfoi"),
            ),
        ],
        [],
        id="COUNT(DISTINCT) over a join",
    ),
    pytest.param(
        "SELECT d.BRAND_NAME, count(*) AS devices FROM device AS d "
        "LEFT JOIN mdrfoi AS m ON d.MDR_REPORT_KEY = m.MDR_REPORT_KEY GROUP BY d.BRAND_NAME",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="left",
            ),
            count_rows("device", "mdrfoi", fanned_out=False),
        ],
        [],
        id="join on a unique key",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi, device "
        "WHERE mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY AND device.BRAND_NAME = 'X'",
        [
            filter_("device.BRAND_NAME = 'X'", "device.BRAND_NAME"),
            REPORT_KEY_JOIN,
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="comma join with a WHERE equality",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi AS m "
        "JOIN device AS d ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY WHERE MDR_REPORT_KEY = '1'",
        [REPORT_KEY_JOIN, count_rows("device", "mdrfoi", fanned_out=True)],
        ["MDR_REPORT_KEY = '1'"],
        id="ambiguous column",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi m, device d, patient p "
        "WHERE m.MDR_REPORT_KEY = d.MDR_REPORT_KEY AND d.MDR_REPORT_KEY = p.MDR_REPORT_KEY",
        [
            REPORT_KEY_JOIN,
            join(
                "device.MDR_REPORT_KEY = patient.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", "patient", fanned_out=True),
        ],
        [],
        id="comma joins chained",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d, patient p, mdrfoi m "
        "WHERE d.MDR_REPORT_KEY = m.MDR_REPORT_KEY AND p.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY "
                "AND patient.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
                equated=(
                    ("device.MDR_REPORT_KEY", "mdrfoi.MDR_REPORT_KEY"),
                    ("mdrfoi.MDR_REPORT_KEY", "patient.MDR_REPORT_KEY"),
                ),
            ),
            count_rows("device", "mdrfoi", "patient", fanned_out=True),
        ],
        [],
        id="comma joins to a table written last",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi m JOIN device d ON 1 = 1 "
        "WHERE m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            join(
                "1 = 1 AND mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="inner join keyed in WHERE",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi m JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY OR m.EVENT_TYPE = d.BRAND_NAME "
        "WHERE m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            join(
                "(mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY "
                "OR mdrfoi.EVENT_TYPE = device.BRAND_NAME) "
                "AND mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.MDR_REPORT_KEY",
                equated=(("device.MDR_REPORT_KEY", "mdrfoi.MDR_REPORT_KEY"),),
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="OR in ON with a key in WHERE",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi m JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY "
        "AND d.BRAND_NAME = (SELECT max(BRAND_NAME) FROM device)",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = d.MDR_REPORT_KEY AND d.BRAND_NAME = "
                "(SELECT MAX(device.BRAND_NAME) FROM device)",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                equated=(("device.MDR_REPORT_KEY", "mdrfoi.MDR_REPORT_KEY"),),
            ),
            counting(
                "MAX(device.BRAND_NAME)", "device.BRAND_NAME", fanned_out=False, tables=("device",)
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="subquery in ON",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi JOIN device USING (MDR_REPORT_KEY) "
        "JOIN patient USING (MDR_REPORT_KEY)",
        [
            REPORT_KEY_JOIN,
            join(
                "COALESCE(mdrfoi.MDR_REPORT_KEY, device.MDR_REPORT_KEY) = patient.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
                equated=(
                    ("device.MDR_REPORT_KEY", "patient.MDR_REPORT_KEY"),
                    ("mdrfoi.MDR_REPORT_KEY", "patient.MDR_REPORT_KEY"),
                ),
            ),
            count_rows("device", "mdrfoi", "patient", fanned_out=True),
        ],
        [],
        id="USING joins chained",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM (mdrfoi, device) "
        "WHERE mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
        [REPORT_KEY_JOIN, count_rows("device", "mdrfoi", fanned_out=True)],
        [],
        id="comma join in parentheses",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi, device "
        "WHERE mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY AND "
        + " AND ".join(["device.BRAND_NAME <> 'X'"] * 3000),
        [
            filter_("device.BRAND_NAME <> 'X'", "device.BRAND_NAME"),
            REPORT_KEY_JOIN,
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="long AND chain",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi AS m "
        "JOIN (SELECT MDR_REPORT_KEY FROM device GROUP BY MDR_REPORT_KEY) AS d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [REPORT_KEY_JOIN, COUNT_ROWS],
        [],
        id="join to a grouped subquery",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM (WITH deaths AS "
        "(SELECT MDR_REPORT_KEY FROM mdrfoi WHERE EVENT_TYPE = 'D') SELECT * FROM deaths) AS d",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="CTE inside a subquery",
    ),
    pytest.param(
        "SELECT count(*) FILTER (WHERE EVENT_TYPE = 'D') AS deaths, count(*) AS total FROM mdrfoi",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            counting(
                "COUNT(*) FILTER(WHERE mdrfoi.EVENT_TYPE = 'D')",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
            COUNT_ROWS,
        ],
        [],
        id="aggregate FILTER",
    ),
    pytest.param(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY PATIENT_SEQUENCE_NUMBER) AS median "
        "FROM patient",
        [
            counting(
                "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY patient.PATIENT_SEQUENCE_NUMBER)",
                "patient.PATIENT_SEQUENCE_NUMBER",
                fanned_out=False,
                tables=("patient",),
            )
        ],
        [],
        id="WITHIN GROUP",
    ),
    pytest.param(
        "SELECT first(EVENT_TYPE) IGNORE NULLS AS first_type FROM mdrfoi",
        [
            counting(
                "FIRST(mdrfoi.EVENT_TYPE) IGNORE NULLS",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            )
        ],
        [],
        id="IGNORE NULLS",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY, "
        "lag(BRAND_NAME) OVER (PARTITION BY MDR_REPORT_KEY ORDER BY BRAND_NAME) AS previous, "
        "rank() OVER (ORDER BY BRAND_NAME) AS brand_rank FROM device",
        [],
        [],
        id="window functions that do not aggregate",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY, count(*) OVER (PARTITION BY MDR_REPORT_KEY) AS per_report "
        "FROM device",
        [
            counting(
                "COUNT(*) OVER (PARTITION BY device.MDR_REPORT_KEY)",
                "device.MDR_REPORT_KEY",
                fanned_out=False,
                tables=("device",),
            )
        ],
        [],
        id="windowed count",
    ),
    pytest.param(
        "SELECT count(*) AS pairs FROM patient p1 JOIN patient p2 "
        "ON p1.MDR_REPORT_KEY = p2.MDR_REPORT_KEY "
        "AND p1.PATIENT_SEQUENCE_NUMBER < p2.PATIENT_SEQUENCE_NUMBER",
        [
            join(
                "p1.MDR_REPORT_KEY = p2.MDR_REPORT_KEY "
                "AND p1.PATIENT_SEQUENCE_NUMBER < p2.PATIENT_SEQUENCE_NUMBER",
                "patient.MDR_REPORT_KEY",
                "patient.PATIENT_SEQUENCE_NUMBER",
                equated=(),
            ),
            count_rows("patient", fanned_out=True),
        ],
        [],
        id="self-join",
    ),
    pytest.param(
        "WITH deaths AS (SELECT MDR_REPORT_KEY FROM mdrfoi WHERE EVENT_TYPE = 'D'), "
        "injuries AS (SELECT MDR_REPORT_KEY FROM mdrfoi WHERE EVENT_TYPE = 'IN') "
        "SELECT count(*) AS reports FROM deaths d JOIN injuries i "
        "ON d.MDR_REPORT_KEY = i.MDR_REPORT_KEY",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            filter_("mdrfoi.EVENT_TYPE = 'IN'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join("d.MDR_REPORT_KEY = i.MDR_REPORT_KEY", "mdrfoi.MDR_REPORT_KEY"),
            COUNT_ROWS,
        ],
        [],
        id="join of two CTEs over one table",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi m WHERE EXISTS "
        "(SELECT 1 FROM device d WHERE d.MDR_REPORT_KEY = m.MDR_REPORT_KEY AND d.BRAND_NAME = 'X')",
        [
            filter_(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            filter_("device.BRAND_NAME = 'X'", "device.BRAND_NAME"),
            filter_(
                "EXISTS(SELECT 1 FROM device AS d "
                "WHERE d.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY AND d.BRAND_NAME = 'X')",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="correlated EXISTS",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d WHERE EXISTS "
        "(SELECT 1 FROM device d2 WHERE d2.MDR_REPORT_KEY = d.MDR_REPORT_KEY "
        "AND d2.BRAND_NAME <> d.BRAND_NAME)",
        [
            filter_("d2.MDR_REPORT_KEY = d.MDR_REPORT_KEY", "device.MDR_REPORT_KEY"),
            filter_("d2.BRAND_NAME <> d.BRAND_NAME", "device.BRAND_NAME"),
            filter_(
                "EXISTS(SELECT 1 FROM device AS d2 "
                "WHERE d2.MDR_REPORT_KEY = d.MDR_REPORT_KEY AND d2.BRAND_NAME <> d.BRAND_NAME)",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
            ),
            count_rows("device", fanned_out=False),
        ],
        [],
        id="correlated EXISTS over the same table",
    ),
    pytest.param(
        "WITH deaths AS (SELECT MDR_REPORT_KEY FROM mdrfoi WHERE EVENT_TYPE = 'D') "
        "SELECT count(*) AS devices FROM device "
        "WHERE EXISTS (SELECT 1 FROM deaths d WHERE d.MDR_REPORT_KEY = device.MDR_REPORT_KEY)",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            filter_(
                "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            filter_(
                "EXISTS(SELECT 1 FROM deaths AS d WHERE d.MDR_REPORT_KEY = device.MDR_REPORT_KEY)",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            count_rows("device", fanned_out=False),
        ],
        [],
        id="EXISTS over a CTE",
    ),
    pytest.param(
        "SELECT split(DATE_RECEIVED, '/')[2] AS yr, split(DATE_RECEIVED, '/')[0] AS mo, "
        "element_at(split(DATE_RECEIVED, '/'), 3) AS yr2, count(*) AS reports "
        "FROM mdrfoi GROUP BY 1, 2, 3",
        [
            date("SPLIT(mdrfoi.DATE_RECEIVED, '/')[2]", "mdrfoi.DATE_RECEIVED"),
            date("SPLIT(mdrfoi.DATE_RECEIVED, '/')[0]", "mdrfoi.DATE_RECEIVED"),
            date("ELEMENT_AT(SPLIT(mdrfoi.DATE_RECEIVED, '/'), 3)", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="date by subscript",
    ),
    pytest.param(
        "WITH t AS (SELECT trim(DATE_RECEIVED) AS received FROM mdrfoi) "
        "SELECT substr(received, 7, 4) AS yr, count(*) AS reports FROM t GROUP BY 1",
        [
            date("TRIM(mdrfoi.DATE_RECEIVED)", "mdrfoi.DATE_RECEIVED"),
            date("SUBSTRING(t.received, 7, 4)", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="date handled again outside a CTE",
    ),
    pytest.param(
        "WITH t AS (SELECT to_date(DATE_RECEIVED, 'MM/dd/yyyy') AS received FROM mdrfoi) "
        "SELECT year(received) AS y, count(*) AS reports FROM t "
        "WHERE received >= '2020-01-01' GROUP BY 1",
        [
            filter_("t.received >= '2020-01-01'", "mdrfoi.DATE_RECEIVED"),
            date("TO_DATE(mdrfoi.DATE_RECEIVED, 'MM/dd/yyyy')", "mdrfoi.DATE_RECEIVED"),
            date("YEAR(t.received)", "mdrfoi.DATE_RECEIVED"),
            date("t.received >= '2020-01-01'", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="date converted in a CTE",
    ),
    pytest.param(
        "WITH t AS (SELECT EVENT_TYPE, count(DATE_RECEIVED) AS dated FROM mdrfoi "
        "GROUP BY EVENT_TYPE) SELECT EVENT_TYPE FROM t WHERE dated > 10",
        [
            filter_("t.dated > 10", "mdrfoi.DATE_RECEIVED"),
            date("COUNT(mdrfoi.DATE_RECEIVED)", "mdrfoi.DATE_RECEIVED"),
            counting(
                "COUNT(mdrfoi.DATE_RECEIVED)",
                "mdrfoi.DATE_RECEIVED",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="a count of dates compared outside its CTE",
    ),
    pytest.param(
        "SELECT date_add(DAY, 30, to_date(DATE_OF_EVENT, 'MM/dd/yyyy')) AS deadline FROM mdrfoi",
        [
            date(
                "DATE_ADD(DAY, 30, TO_DATE(mdrfoi.DATE_OF_EVENT, 'MM/dd/yyyy'))",
                "mdrfoi.DATE_OF_EVENT",
            )
        ],
        [],
        id="date_add with a unit",
    ),
    pytest.param(
        "SELECT CAST(MDR_REPORT_KEY AS DECIMAL(10, 2)) AS k, "
        "CASE WHEN EVENT_TYPE IS NULL THEN 'none' ELSE EVENT_TYPE || '!' END AS t FROM mdrfoi "
        "WHERE NOT (-length(EVENT_TYPE) * 2 + 4 / 2 - 7 % 3 - div(9, 2) > 3) "
        "AND REPORT_SOURCE_CODE <=> 'M' AND EVENT_TYPE ILIKE 'd%' AND TRUE LIMIT 10 OFFSET 5",
        [
            filter_(
                "NOT (-LENGTH(mdrfoi.EVENT_TYPE) * 2 + 4 / 2 - 7 % 3 - (9 DIV 2) > 3)",
                "mdrfoi.EVENT_TYPE",
            ),
            filter_(
                "mdrfoi.REPORT_SOURCE_CODE IS NOT DISTINCT FROM 'M'", "mdrfoi.REPORT_SOURCE_CODE"
            ),
            filter_("mdrfoi.EVENT_TYPE ILIKE 'd%'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
        ],
        [],
        id="casts, CASE, operators and LIMIT",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY FROM mdrfoi INTERSECT SELECT MDR_REPORT_KEY FROM device "
        "EXCEPT SELECT MDR_REPORT_KEY FROM patient",
        [],
        [],
        id="INTERSECT and EXCEPT",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, last(REPORT_SOURCE_CODE) RESPECT NULLS AS latest FROM mdrfoi "
        "GROUP BY EVENT_TYPE HAVING count(*) > 1",
        [
            counting(
                "LAST(mdrfoi.REPORT_SOURCE_CODE) RESPECT NULLS",
                "mdrfoi.REPORT_SOURCE_CODE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
            COUNT_ROWS,
        ],
        [],
        id="HAVING and RESPECT NULLS",
    ),
    pytest.param(
        "SELECT row_number() OVER w AS n FROM mdrfoi WINDOW w AS (PARTITION BY EVENT_TYPE "
        "ORDER BY DATE_RECEIVED ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)",
        [date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED")],
        [],
        id="named window with a frame",
    ),
    pytest.param(
        "SELECT to_date(DATE_RECEIVED, 'MM/dd/yyyy') + INTERVAL 30 DAY AS due FROM mdrfoi",
        [date("TO_DATE(mdrfoi.DATE_RECEIVED, 'MM/dd/yyyy')", "mdrfoi.DATE_RECEIVED")],
        [],
        id="INTERVAL",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d "
        "JOIN mdrfoi m ON trim(d.MDR_REPORT_KEY) = m.MDR_REPORT_KEY",
        [
            join(
                "TRIM(device.MDR_REPORT_KEY) = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=False),
        ],
        [],
        id="join key that is an expression",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d "
        "JOIN mdrfoi m ON CAST(d.MDR_REPORT_KEY AS INT) = m.MDR_REPORT_KEY",
        [
            join(
                "CAST(device.MDR_REPORT_KEY AS INT) = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="join key compared as a number",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d "
        "JOIN mdrfoi m ON d.MDR_REPORT_KEY <=> m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY IS NOT DISTINCT FROM mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="join key compared with <=>",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi m "
        "JOIN device d ON COALESCE(m.MDR_REPORT_KEY, m.EVENT_TYPE) = d.MDR_REPORT_KEY",
        [
            join(
                "COALESCE(mdrfoi.MDR_REPORT_KEY, mdrfoi.EVENT_TYPE) = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="join key that is a COALESCE over one source",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device d JOIN (SELECT MDR_REPORT_KEY FROM mdrfoi "
        "GROUP BY MDR_REPORT_KEY GROUPING SETS ((MDR_REPORT_KEY), (MDR_REPORT_KEY))) AS m "
        "ON d.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", fanned_out=True),
        ],
        [],
        id="join to a subquery grouped by GROUPING SETS",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, REPORT_SOURCE_CODE, grouping(EVENT_TYPE) AS g, grouping_id() AS gid, "
        "count(*) AS reports FROM mdrfoi GROUP BY ROLLUP (EVENT_TYPE, REPORT_SOURCE_CODE)",
        [COUNT_ROWS],
        [],
        id="ROLLUP and grouping()",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, count(*) AS reports FROM mdrfoi "
        "GROUP BY EVENT_TYPE, REPORT_SOURCE_CODE WITH ROLLUP",
        [COUNT_ROWS],
        [],
        id="WITH ROLLUP",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, count(*) AS reports FROM mdrfoi "
        "GROUP BY CUBE (EVENT_TYPE, DATE_RECEIVED)",
        [date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"), COUNT_ROWS],
        [],
        id="CUBE over a date",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, count(*) AS reports FROM mdrfoi "
        "GROUP BY GROUPING SETS ((EVENT_TYPE), (DATE_RECEIVED), ())",
        [date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"), COUNT_ROWS],
        [],
        id="GROUPING SETS over a date",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE DATE_RECEIVED LIKE '%!_%' ESCAPE '!'",
        [
            filter_("mdrfoi.DATE_RECEIVED LIKE '%!_%' ESCAPE '!'", "mdrfoi.DATE_RECEIVED"),
            date("mdrfoi.DATE_RECEIVED LIKE '%!_%' ESCAPE '!'", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="LIKE ESCAPE",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE MDR_REPORT_KEY = ANY (SELECT MDR_REPORT_KEY FROM device WHERE BRAND_NAME = 'X') "
        "AND MDR_REPORT_KEY <> ALL (SELECT MDR_REPORT_KEY FROM patient)",
        [
            filter_("device.BRAND_NAME = 'X'", "device.BRAND_NAME"),
            filter_(
                "mdrfoi.MDR_REPORT_KEY = ANY (SELECT device.MDR_REPORT_KEY "
                "FROM device WHERE device.BRAND_NAME = 'X')",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            filter_(
                "mdrfoi.MDR_REPORT_KEY <> ALL (SELECT patient.MDR_REPORT_KEY FROM patient)",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="ANY and ALL",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE MDR_REPORT_KEY = SOME (SELECT MDR_REPORT_KEY FROM device)",
        [
            filter_(
                "mdrfoi.MDR_REPORT_KEY = ANY (SELECT device.MDR_REPORT_KEY FROM device)",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="SOME",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi "
        "WHERE (EVENT_TYPE, REPORT_SOURCE_CODE) IN (('D', 'M'), ('IN', 'P'))",
        [
            filter_(
                "(mdrfoi.EVENT_TYPE, mdrfoi.REPORT_SOURCE_CODE) IN (('D', 'M'), ('IN', 'P'))",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            code("mdrfoi.REPORT_SOURCE_CODE", "P"),
            COUNT_ROWS,
        ],
        [],
        id="tuple IN",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE (MDR_REPORT_KEY, EVENT_TYPE) IN "
        "(SELECT MDR_REPORT_KEY, BRAND_NAME FROM device)",
        [
            filter_(
                "(mdrfoi.MDR_REPORT_KEY, mdrfoi.EVENT_TYPE) IN "
                "(SELECT device.MDR_REPORT_KEY, "
                "device.BRAND_NAME FROM device)",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="tuple IN a subquery",
    ),
    pytest.param(
        "SELECT * FROM (SELECT EVENT_TYPE, REPORT_SOURCE_CODE FROM mdrfoi "
        "WHERE REPORT_SOURCE_CODE = 'M') PIVOT (count(*) FOR EVENT_TYPE IN ('D', 'IN'))",
        [
            filter_("mdrfoi.REPORT_SOURCE_CODE = 'M'", "mdrfoi.REPORT_SOURCE_CODE"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
        ],
        ["PIVOT(COUNT(*) FOR EVENT_TYPE IN ('D', 'IN'))"],
        id="PIVOT",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM mdrfoi PIVOT (count(*) FOR EVENT_TYPE IN ('D', 'IN')) "
        "AS p JOIN device d ON p.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            count_rows("device", fanned_out=True),
        ],
        [
            "PIVOT(COUNT(*) FOR EVENT_TYPE IN ('D', 'IN'))",
            "p.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
        ],
        id="PIVOT joined to a table",
    ),
    pytest.param(
        "SELECT count(*) AS dates FROM "
        "(SELECT MDR_REPORT_KEY, DATE_RECEIVED, DATE_OF_EVENT FROM mdrfoi) "
        "UNPIVOT (d FOR which IN (DATE_RECEIVED, DATE_OF_EVENT))",
        [count_rows("mdrfoi", fanned_out=True)],
        ["UNPIVOT(d FOR which IN (DATE_RECEIVED, DATE_OF_EVENT))"],
        id="UNPIVOT",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi TABLESAMPLE (10 PERCENT) WHERE EVENT_TYPE = 'D'",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        ["TABLESAMPLE (10 PERCENT)"],
        id="TABLESAMPLE",
    ),
    pytest.param(
        "SELECT count(*) AS words FROM foitext "
        "LATERAL VIEW OUTER explode(split(FOI_TEXT, ' ')) t AS word",
        [count_rows("foitext", fanned_out=True)],
        ["LATERAL VIEW OUTER EXPLODE(SPLIT(foitext.FOI_TEXT, ' ')) t AS word"],
        id="LATERAL VIEW OUTER",
    ),
    pytest.param(
        "SELECT EVENT_TYPE, DATE_RECEIVED FROM mdrfoi "
        "DISTRIBUTE BY EVENT_TYPE SORT BY DATE_RECEIVED",
        [date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED")],
        [],
        id="DISTRIBUTE BY and SORT BY",
    ),
    pytest.param(
        "SELECT EVENT_TYPE FROM mdrfoi CLUSTER BY DATE_RECEIVED",
        [date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED")],
        [],
        id="CLUSTER BY",
    ),
    pytest.param(
        "SELECT FOI_TEXT:items[0].kind AS kind FROM foitext WHERE FOI_TEXT:items[*].kind = 'x'",
        [filter_("foitext.FOI_TEXT:items[*].kind = 'x'", "foitext.FOI_TEXT")],
        [],
        id="colon path with subscripts",
    ),
    pytest.param(
        "SELECT count(*) AS rows FROM mdrfoi LATERAL VIEW explode(array('a', 'b')) t AS v",
        [count_rows("mdrfoi", fanned_out=True)],
        [],
        id="LATERAL VIEW of a constant",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM "
        "(SELECT explode(array(MDR_REPORT_KEY, EVENT_TYPE)) AS v FROM mdrfoi) AS t",
        [count_rows("mdrfoi", fanned_out=True)],
        [],
        id="explode in the select list of a subquery",
    ),
    pytest.param(
        "SELECT t.label, count(*) AS reports FROM mdrfoi m "
        "JOIN (VALUES ('D', 'death'), ('IN', 'injury')) AS t(code, label) "
        "ON m.EVENT_TYPE = t.code GROUP BY t.label",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join("mdrfoi.EVENT_TYPE = t.code", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="join to VALUES",
    ),
    pytest.param(
        "SELECT * FROM VALUES ('D', 'death'), ('IN', 'injury') AS t(code, label)",
        [],
        [],
        id="VALUES as the only source",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE EVENT_TYPE IN (VALUES ('D'), ('IN'))",
        [
            filter_("mdrfoi.EVENT_TYPE IN (VALUES ('D'), ('IN'))", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="IN VALUES",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi a, mdrfoi b, "
        "(SELECT MDR_REPORT_KEY FROM device GROUP BY MDR_REPORT_KEY) dk "
        "WHERE a.DATE_RECEIVED = b.DATE_RECEIVED AND b.MDR_REPORT_KEY = dk.MDR_REPORT_KEY "
        "AND a.MDR_REPORT_KEY = '1234'",
        SAME_DAY_REPORTS,
        [],
        id="comma join on a key that is unique only on a later source",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi a JOIN mdrfoi b ON a.DATE_RECEIVED = b.DATE_RECEIVED "
        "JOIN (SELECT MDR_REPORT_KEY FROM device GROUP BY MDR_REPORT_KEY) dk "
        "ON b.MDR_REPORT_KEY = dk.MDR_REPORT_KEY WHERE a.MDR_REPORT_KEY = '1234'",
        SAME_DAY_REPORTS,
        [],
        id="the same joins written with ON",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM device d, "
        "(mdrfoi m JOIN patient p ON m.MDR_REPORT_KEY = p.MDR_REPORT_KEY) "
        "WHERE d.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            join(
                "mdrfoi.MDR_REPORT_KEY = patient.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", "patient", fanned_out=True),
        ],
        [],
        id="comma join to a join in parentheses",
    ),
    pytest.param(
        "SELECT count(*) AS devices FROM device JOIN mdrfoi USING (MDR_REPORT_KEY) "
        "JOIN (SELECT MDR_REPORT_KEY, count(*) AS n_patients FROM patient "
        "GROUP BY MDR_REPORT_KEY) pc USING (MDR_REPORT_KEY)",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            join(
                "COALESCE(device.MDR_REPORT_KEY, mdrfoi.MDR_REPORT_KEY) = patient.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
                equated=(
                    ("device.MDR_REPORT_KEY", "patient.MDR_REPORT_KEY"),
                    ("mdrfoi.MDR_REPORT_KEY", "patient.MDR_REPORT_KEY"),
                ),
            ),
            count_rows("patient", fanned_out=False),
            count_rows("device", "mdrfoi", fanned_out=False),
        ],
        [],
        id="USING join to a source unique on the key",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM device d RIGHT JOIN mdrfoi m "
        "ON d.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="right",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="RIGHT JOIN keeping the rows that repeat",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m RIGHT JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="right",
            ),
            count_rows("device", "mdrfoi", fanned_out=False),
        ],
        [],
        id="RIGHT JOIN to a source unique on the key",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM device d FULL JOIN mdrfoi m "
        "ON d.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
        [
            join(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="full",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="FULL JOIN with the repeating side first",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m FULL JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="full",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="FULL JOIN with the repeating side second",
    ),
    pytest.param(
        "SELECT count(DISTINCT DATE_RECEIVED) AS days, max(DATE_RECEIVED) AS latest FROM mdrfoi",
        [
            date("COUNT(DISTINCT mdrfoi.DATE_RECEIVED)", "mdrfoi.DATE_RECEIVED"),
            date("MAX(mdrfoi.DATE_RECEIVED)", "mdrfoi.DATE_RECEIVED"),
            counting(
                "COUNT(DISTINCT mdrfoi.DATE_RECEIVED)",
                "mdrfoi.DATE_RECEIVED",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
            counting(
                "MAX(mdrfoi.DATE_RECEIVED)",
                "mdrfoi.DATE_RECEIVED",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="COUNT(DISTINCT) of a date",
    ),
    pytest.param(
        "SELECT substr((DATE_RECEIVED), 7, 4) AS y FROM mdrfoi WHERE (DATE_OF_EVENT) LIKE '%/2026'",
        [
            filter_("(mdrfoi.DATE_OF_EVENT) LIKE '%/2026'", "mdrfoi.DATE_OF_EVENT"),
            date("SUBSTRING((mdrfoi.DATE_RECEIVED), 7, 4)", "mdrfoi.DATE_RECEIVED"),
            date("(mdrfoi.DATE_OF_EVENT) LIKE '%/2026'", "mdrfoi.DATE_OF_EVENT"),
        ],
        [],
        id="date column in parentheses",
    ),
    pytest.param(
        "WITH a AS (SELECT MDR_REPORT_KEY AS report FROM mdrfoi WHERE EVENT_TYPE = 'D'), "
        "b AS (SELECT MDR_REPORT_KEY AS report FROM mdrfoi WHERE EVENT_TYPE = 'IN') "
        "SELECT count(*) AS n FROM a JOIN b ON a.report = b.report",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            filter_("mdrfoi.EVENT_TYPE = 'IN'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join("a.report = b.report", "mdrfoi.MDR_REPORT_KEY"),
            COUNT_ROWS,
        ],
        [],
        id="join of two CTEs that rename one column",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m SEMI JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY "
        "ANTI JOIN patient p ON m.MDR_REPORT_KEY = p.MDR_REPORT_KEY",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                join_type="left semi",
            ),
            join(
                "mdrfoi.MDR_REPORT_KEY = patient.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
                join_type="left anti",
            ),
            COUNT_ROWS,
        ],
        [],
        id="SEMI JOIN and ANTI JOIN",
    ),
    pytest.param(
        "SELECT substr(DATE_RECEIVED, 7, 4), count(*) AS n FROM mdrfoi GROUP BY 1 ORDER BY 1",
        [date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED"), COUNT_ROWS],
        [],
        id="ORDER BY the position of a date expression",
    ),
    pytest.param(
        "SELECT DATE_RECEIVED AS r FROM mdrfoi ORDER BY substr(r, 7, 4)",
        [date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED")],
        [],
        id="ORDER BY an expression over an output name",
    ),
    pytest.param(
        "SELECT pos, count(*) AS n FROM mdrfoi "
        "LATERAL VIEW posexplode(array(DATE_RECEIVED, DATE_OF_EVENT)) t AS pos, dt "
        "WHERE pos < 2 GROUP BY pos",
        [
            filter_("t.pos < 2", "mdrfoi.DATE_OF_EVENT", "mdrfoi.DATE_RECEIVED"),
            date(
                "POSEXPLODE(ARRAY(mdrfoi.DATE_RECEIVED, mdrfoi.DATE_OF_EVENT))",
                "mdrfoi.DATE_OF_EVENT",
                "mdrfoi.DATE_RECEIVED",
            ),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="posexplode position of dates",
    ),
    pytest.param(
        "WITH r AS (SELECT MDR_REPORT_KEY, CASE WHEN to_date(DATE_RECEIVED, 'MM/dd/yyyy') "
        ">= '2025-01-01' THEN 'recent' ELSE 'older' END AS period FROM mdrfoi), "
        "s AS (SELECT period FROM r) "
        "SELECT period, count(*) AS n FROM s WHERE period = 'recent' GROUP BY period",
        [
            filter_("s.period = 'recent'", "mdrfoi.DATE_RECEIVED"),
            date("TO_DATE(mdrfoi.DATE_RECEIVED, 'MM/dd/yyyy')", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="label chosen by a date comparison",
    ),
    pytest.param(
        "SELECT y, count(*) AS n FROM (SELECT substr(DATE_RECEIVED, 7, 4) AS y FROM mdrfoi) "
        "WHERE y <> '2025' GROUP BY y",
        [
            filter_("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED"),
            date("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            date("y", "mdrfoi.DATE_RECEIVED"),
            COUNT_ROWS,
        ],
        [],
        id="a subquery without a name",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE MDR_REPORT_KEY IN (SELECT * FROM (SELECT max(MDR_REPORT_KEY) FROM device))",
        [
            filter_(
                "mdrfoi.MDR_REPORT_KEY IN (SELECT * FROM (SELECT MAX(device.MDR_REPORT_KEY) "
                "FROM device))",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            counting(
                "MAX(device.MDR_REPORT_KEY)",
                "device.MDR_REPORT_KEY",
                fanned_out=False,
                tables=("device",),
            ),
            COUNT_ROWS,
        ],
        [],
        id="a star over an unnamed expression",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m WHERE EXISTS (SELECT d.MDR_REPORT_KEY, count(*) "
        "FROM device d WHERE d.MDR_REPORT_KEY = m.MDR_REPORT_KEY GROUP BY 1 ORDER BY 2 DESC)",
        [
            filter_(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            filter_(
                "EXISTS(SELECT d.MDR_REPORT_KEY, COUNT(*) FROM device AS d "
                "WHERE d.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY "
                "GROUP BY d.MDR_REPORT_KEY ORDER BY 2 DESC)",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", fanned_out=False),
            COUNT_ROWS,
        ],
        [],
        id="ORDER BY the position of an unnamed output in a subquery",
    ),
    pytest.param(
        "WITH device AS (SELECT * FROM device WHERE BRAND_NAME = 'X') SELECT count(*) AS n "
        "FROM device WHERE MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM main.dataset.device)",
        [
            filter_("device.BRAND_NAME = 'X'", "device.BRAND_NAME"),
            filter_(
                "device.MDR_REPORT_KEY IN (SELECT device.MDR_REPORT_KEY FROM main.dataset.device)",
                "device.MDR_REPORT_KEY",
            ),
            count_rows("device", fanned_out=False),
        ],
        [],
        id="a table named like a CTE keeps its schema",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE MDR_REPORT_KEY IN "
        "(SELECT k FROM (SELECT max(MDR_REPORT_KEY) FROM device) AS t(k))",
        [
            filter_(
                "mdrfoi.MDR_REPORT_KEY IN "
                "(SELECT t.k FROM (SELECT MAX(device.MDR_REPORT_KEY) FROM device) AS t(k))",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            counting(
                "MAX(device.MDR_REPORT_KEY)",
                "device.MDR_REPORT_KEY",
                fanned_out=False,
                tables=("device",),
            ),
            COUNT_ROWS,
        ],
        [],
        id="a subquery that names its columns",
    ),
    pytest.param(
        "SELECT max(n) AS m FROM (SELECT count(*) AS n FROM foitext) AS t",
        [
            count_rows("foitext", fanned_out=False),
            counting("MAX(t.n)", fanned_out=False, tables=()),
        ],
        [],
        id="an aggregate over an aggregate without GROUP BY",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE EVENT_TYPE = 0",
        [
            filter_("mdrfoi.EVENT_TYPE = 0", "mdrfoi.EVENT_TYPE"),
            Call("code meaning", ("mdrfoi.EVENT_TYPE",), "0"),
            COUNT_ROWS,
        ],
        [],
        id="a number compared with a coded column",
    ),
    pytest.param(
        "SELECT count(*) AS cancelled FROM flights WHERE Cancelled = 1",
        [
            filter_("flights.Cancelled = 1", "flights.Cancelled"),
            Call("code meaning", ("flights.Cancelled",), "1", value="1"),
            count_rows("flights", fanned_out=False),
        ],
        [],
        id="a number compared with a number column's codes",
    ),
    pytest.param(
        "SELECT count(*) AS flights FROM flights f "
        "JOIN airport_ids a ON f.OriginAirportID = a.code",
        [
            join(
                "flights.OriginAirportID = airport_ids.code",
                "airport_ids.code",
                "flights.OriginAirportID",
            ),
            count_rows("airport_ids", "flights", fanned_out=False),
        ],
        [],
        id="join key of two number columns",
    ),
    pytest.param(
        "SELECT count(*) AS flights FROM flights f JOIN airports a ON f.OriginAirportID = a.code",
        [
            join(
                "flights.OriginAirportID = airports.code",
                "airports.code",
                "flights.OriginAirportID",
            ),
            count_rows("airports", "flights", fanned_out=True),
        ],
        [],
        id="join key of a number column and a text column",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT * FROM device) JOIN (SELECT * FROM device) "
        "USING (MDR_REPORT_KEY)",
        [
            join("USING (MDR_REPORT_KEY)", "device.MDR_REPORT_KEY"),
            count_rows("device", fanned_out=True),
        ],
        [],
        id="USING join of two unnamed subqueries",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT MDR_REPORT_KEY, BRAND_NAME FROM device) "
        "NATURAL JOIN (SELECT MDR_REPORT_KEY, BRAND_NAME FROM device)",
        [
            join(
                "USING (MDR_REPORT_KEY, BRAND_NAME)",
                "device.BRAND_NAME",
                "device.MDR_REPORT_KEY",
                equated=(),
            ),
            count_rows("device", fanned_out=True),
        ],
        [],
        id="NATURAL join of two unnamed subqueries",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT substr(DATE_RECEIVED, 7, 4) AS y FROM mdrfoi) "
        "JOIN (SELECT substr(DATE_OF_EVENT, 7, 4) AS y FROM mdrfoi) USING (y)",
        [
            join("USING (y)", "mdrfoi.DATE_OF_EVENT", "mdrfoi.DATE_RECEIVED", equated=()),
            date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED"),
            date("SUBSTRING(mdrfoi.DATE_OF_EVENT, 7, 4)", "mdrfoi.DATE_OF_EVENT"),
            date("USING (y)", "mdrfoi.DATE_OF_EVENT", "mdrfoi.DATE_RECEIVED"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="USING join of two unnamed subqueries on different date columns",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM ("
        "SELECT y FROM (SELECT substr(DATE_RECEIVED, 7, 4) AS y FROM mdrfoi) WHERE y <> '2025' "
        "UNION ALL "
        "SELECT y FROM (SELECT substr(DATE_RECEIVED, 1, 4) AS y FROM mdrfoi) WHERE y <> '2025'"
        ") AS u",
        [
            filter_("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            filter_("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            date("SUBSTRING(mdrfoi.DATE_RECEIVED, 7, 4)", "mdrfoi.DATE_RECEIVED"),
            date("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            date("SUBSTRING(mdrfoi.DATE_RECEIVED, 1, 4)", "mdrfoi.DATE_RECEIVED"),
            date("y <> '2025'", "mdrfoi.DATE_RECEIVED"),
            count_rows("mdrfoi", fanned_out=False),
        ],
        [],
        id="the same filter on two unnamed subqueries",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EXISTS (SELECT *, "
        "(SELECT max(BRAND_NAME) FROM device) AS b FROM patient p "
        "WHERE p.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY)",
        [
            filter_(
                "patient.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            filter_(
                "EXISTS(SELECT *, (SELECT MAX(device.BRAND_NAME) FROM device) AS b "
                "FROM patient AS p WHERE p.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY)",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            counting(
                "MAX(device.BRAND_NAME)",
                "device.BRAND_NAME",
                fanned_out=False,
                tables=("device",),
            ),
            COUNT_ROWS,
        ],
        [],
        id="a starred select list with a subquery",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EXISTS (SELECT *, "
        "CASE WHEN p.MDR_REPORT_KEY = SOME (SELECT MDR_REPORT_KEY FROM device) THEN 1 END AS f "
        "FROM patient p WHERE p.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY)",
        [
            filter_(
                "patient.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            filter_(
                "EXISTS(SELECT *, "
                "CASE WHEN p.MDR_REPORT_KEY = ANY (SELECT device.MDR_REPORT_KEY FROM device) "
                "THEN 1 END AS f FROM patient AS p WHERE p.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY)",
                "mdrfoi.MDR_REPORT_KEY",
                "patient.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="a starred select list with SOME",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m WHERE EXISTS "
        "(SELECT *, m.EVENT_TYPE AS e FROM device d WHERE d.MDR_REPORT_KEY = m.MDR_REPORT_KEY)",
        [
            filter_(
                "device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            filter_(
                "EXISTS(SELECT *, mdrfoi.EVENT_TYPE AS e FROM device AS d "
                "WHERE d.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY)",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            COUNT_ROWS,
        ],
        [],
        id="a starred select list with an outer column",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM "
        "(SELECT MDR_REPORT_KEY FROM foitext EXCEPT ALL SELECT MDR_REPORT_KEY FROM mdrfoi) AS t",
        [count_rows("foitext", fanned_out=False)],
        [],
        id="EXCEPT ALL counts the rows of its first branch",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT MDR_REPORT_KEY FROM mdrfoi EXCEPT ALL "
        "SELECT explode(array(MDR_REPORT_KEY, EVENT_TYPE)) AS k FROM mdrfoi) AS t",
        [count_rows("mdrfoi", fanned_out=False)],
        [],
        id="EXCEPT ALL repeats no row its second branch repeats",
    ),
    pytest.param(
        "WITH s AS (SELECT MDR_REPORT_KEY, DATE_RECEIVED, DATE_OF_EVENT FROM mdrfoi) "
        "SELECT count(*) AS dates FROM s UNPIVOT (d FOR which IN (DATE_RECEIVED, DATE_OF_EVENT))",
        [count_rows("mdrfoi", fanned_out=True)],
        ["UNPIVOT(d FOR which IN (DATE_RECEIVED, DATE_OF_EVENT))"],
        id="UNPIVOT of a CTE",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT sum(count(*)) OVER () AS total FROM mdrfoi) AS t",
        [
            counting("SUM(COUNT(*)) OVER ()", fanned_out=False, tables=("mdrfoi",)),
            count_rows("mdrfoi", fanned_out=False),
            count_rows(fanned_out=False),
        ],
        [],
        id="a window over an aggregate groups the rows",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT count(*) AS c FROM mdrfoi m "
        "JOIN foitext f ON m.MDR_REPORT_KEY = f.MDR_REPORT_KEY) AS t",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = foitext.MDR_REPORT_KEY",
                "foitext.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("foitext", "mdrfoi", fanned_out=True),
            count_rows(fanned_out=False),
        ],
        [],
        id="an aggregate without GROUP BY over a join returns one row",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT f.MDR_REPORT_KEY FROM mdrfoi m "
        "JOIN foitext f ON m.MDR_REPORT_KEY = f.MDR_REPORT_KEY "
        "UNION SELECT MDR_REPORT_KEY FROM device) AS t",
        [
            join(
                "mdrfoi.MDR_REPORT_KEY = foitext.MDR_REPORT_KEY",
                "foitext.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows(fanned_out=False),
        ],
        [],
        id="UNION removes the rows a join repeated",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT MDR_REPORT_KEY FROM mdrfoi INTERSECT ALL "
        "SELECT explode(array(MDR_REPORT_KEY, EVENT_TYPE)) AS k FROM mdrfoi) AS t",
        [count_rows("mdrfoi", fanned_out=False)],
        [],
        id="INTERSECT ALL repeats no row one branch does not",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM (SELECT explode(array(MDR_REPORT_KEY)) AS k FROM mdrfoi "
        "INTERSECT ALL SELECT explode(array(MDR_REPORT_KEY, EVENT_TYPE)) AS k FROM mdrfoi) AS t",
        [count_rows("mdrfoi", fanned_out=True)],
        [],
        id="INTERSECT ALL repeats a row every branch repeats",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE MDR_REPORT_KEY IN "
        "(SELECT MDR_REPORT_KEY FROM (SELECT * FROM foitext WHERE TEXT_TYPE_CODE = 'D'))",
        [
            filter_("foitext.TEXT_TYPE_CODE = 'D'", "foitext.TEXT_TYPE_CODE"),
            filter_(
                "mdrfoi.MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM "
                "(SELECT * FROM foitext WHERE foitext.TEXT_TYPE_CODE = 'D'))",
                "foitext.MDR_REPORT_KEY",
                "foitext.TEXT_TYPE_CODE",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            code("foitext.TEXT_TYPE_CODE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="a filter rests only on the outputs of a starred subquery it reads",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE MDR_REPORT_KEY = "
        "(SELECT count(*) FROM (SELECT DISTINCT MDR_REPORT_KEY, TEXT_TYPE_CODE FROM foitext))",
        [
            filter_(
                "mdrfoi.MDR_REPORT_KEY = (SELECT COUNT(*) FROM "
                "(SELECT DISTINCT foitext.MDR_REPORT_KEY, foitext.TEXT_TYPE_CODE FROM foitext))",
                "foitext.MDR_REPORT_KEY",
                "foitext.TEXT_TYPE_CODE",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows(fanned_out=False),
            COUNT_ROWS,
        ],
        [],
        id="every output of a subquery that removes duplicates decides its rows",
    ),
    pytest.param(
        "SELECT upper(BRAND_NAME) FROM device UNION SELECT upper(BRAND_NAME) FROM device "
        "ORDER BY 1",
        [],
        [],
        id="ORDER BY the position of a UNION's output",
    ),
    pytest.param(
        "SELECT DATE_RECEIVED FROM mdrfoi UNION SELECT DATE_OF_EVENT FROM mdrfoi "
        "ORDER BY DATE_RECEIVED",
        [date("DATE_RECEIVED", "mdrfoi.DATE_OF_EVENT", "mdrfoi.DATE_RECEIVED")],
        [],
        id="ORDER BY the name of a UNION's output",
    ),
    # A code value compared with a coded column, wherever the comparison is.
    pytest.param(
        "SELECT count_if(EVENT_TYPE = 'DEATH') AS deaths, count_if(EVENT_TYPE = 'D') AS d "
        "FROM mdrfoi",
        [
            code("mdrfoi.EVENT_TYPE", "DEATH"),
            code("mdrfoi.EVENT_TYPE", "D"),
            counting(
                "COUNT_IF(mdrfoi.EVENT_TYPE = 'DEATH')",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
            counting(
                "COUNT_IF(mdrfoi.EVENT_TYPE = 'D')",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="code value in count_if",
    ),
    pytest.param(
        "SELECT sum(CASE WHEN EVENT_TYPE = 'D' THEN 1 ELSE 0 END) AS deaths FROM mdrfoi",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            counting(
                "SUM(CASE WHEN mdrfoi.EVENT_TYPE = 'D' THEN 1 ELSE 0 END)",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="code value in a CASE inside an aggregate",
    ),
    pytest.param(
        "SELECT CASE WHEN EVENT_TYPE = 'D' THEN 'death' END AS k, count(*) AS n FROM mdrfoi "
        "GROUP BY 1",
        [code("mdrfoi.EVENT_TYPE", "D"), COUNT_ROWS],
        [],
        id="code value in a CASE that is grouped on",
    ),
    pytest.param(
        "SELECT if(EVENT_TYPE IN ('D', 'IN'), 'serious', 'other') AS k FROM mdrfoi",
        [code("mdrfoi.EVENT_TYPE", "D"), code("mdrfoi.EVENT_TYPE", "IN")],
        [],
        id="code values in the condition of if()",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m JOIN device d "
        "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY AND m.EVENT_TYPE = 'D'",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            join(
                "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY AND mdrfoi.EVENT_TYPE = 'D'",
                "device.MDR_REPORT_KEY",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.MDR_REPORT_KEY",
                equated=(("device.MDR_REPORT_KEY", "mdrfoi.MDR_REPORT_KEY"),),
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="code value in a join condition",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY, EVENT_TYPE <> 'D' AS survived, EVENT_TYPE <=> 'IN' AS injured, "
        "REPORT_SOURCE_CODE IS DISTINCT FROM 'M' AS other FROM mdrfoi",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
        ],
        [],
        id="code values compared in the select list",
    ),
    pytest.param(
        "SELECT MDR_REPORT_KEY, row_number() OVER (PARTITION BY EVENT_TYPE = 'D' "
        "ORDER BY DATE_RECEIVED) AS n FROM mdrfoi ORDER BY REPORT_SOURCE_CODE = 'M'",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            date("mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_RECEIVED"),
        ],
        [],
        id="code values in a window and in ORDER BY",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi GROUP BY EVENT_TYPE = 'D'",
        [code("mdrfoi.EVENT_TYPE", "D"), COUNT_ROWS],
        [],
        id="code value in GROUP BY",
    ),
    pytest.param(
        "SELECT CASE EVENT_TYPE WHEN 'D' THEN 'death' WHEN 'IN' THEN 'injury' END AS k FROM mdrfoi",
        [code("mdrfoi.EVENT_TYPE", "D"), code("mdrfoi.EVENT_TYPE", "IN")],
        [],
        id="code values in a CASE that compares one expression",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE array_contains(array('D', 'IN'), EVENT_TYPE)",
        [
            filter_("ARRAY_CONTAINS(ARRAY('D', 'IN'), mdrfoi.EVENT_TYPE)", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="code values in array_contains",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE 'D' IN (EVENT_TYPE, REPORT_SOURCE_CODE)",
        [
            filter_(
                "'D' IN (mdrfoi.EVENT_TYPE, mdrfoi.REPORT_SOURCE_CODE)",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.REPORT_SOURCE_CODE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value IN a list of coded columns",
    ),
    pytest.param(
        "SELECT count(nullif(EVENT_TYPE, 'D')) AS n FROM mdrfoi",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            counting(
                "COUNT(NULLIF(mdrfoi.EVENT_TYPE, 'D'))",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="code value in nullif",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE upper(trim(EVENT_TYPE)) = 'D'",
        [
            filter_("UPPER(TRIM(mdrfoi.EVENT_TYPE)) = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value compared with the column under trim and upper",
    ),
    pytest.param(
        "WITH t AS (SELECT upper(EVENT_TYPE) AS e FROM mdrfoi) "
        "SELECT count(*) AS n FROM t WHERE e = 'D'",
        [filter_("t.e = 'D'", "mdrfoi.EVENT_TYPE"), code("mdrfoi.EVENT_TYPE", "D"), COUNT_ROWS],
        [],
        id="code value compared with the column under upper in a CTE",
    ),
    pytest.param(
        "SELECT count_if(m.EVENT_TYPE = 'D') AS deaths FROM mdrfoi m WHERE EVENT_TYPE IN ('D')",
        [
            filter_("mdrfoi.EVENT_TYPE IN ('D')", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            counting(
                "COUNT_IF(mdrfoi.EVENT_TYPE = 'D')",
                "mdrfoi.EVENT_TYPE",
                fanned_out=False,
                tables=("mdrfoi",),
            ),
        ],
        [],
        id="one code meaning per column and value",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE EVENT_TYPE IN (SELECT code FROM VALUES ('D'), ('IN') AS t(code))",
        [
            filter_(
                "mdrfoi.EVENT_TYPE IN (SELECT t.code FROM VALUES ('D'), ('IN') AS t(code))",
                "mdrfoi.EVENT_TYPE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="code values IN a subquery over VALUES",
    ),
    pytest.param(
        "WITH c AS (SELECT 'D' AS code UNION ALL SELECT 'IN') "
        "SELECT count(*) AS n FROM mdrfoi m JOIN c ON m.EVENT_TYPE = c.code",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join("mdrfoi.EVENT_TYPE = c.code", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code values selected by a CTE that is joined",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi JOIN (VALUES ('D')) AS t(EVENT_TYPE) USING (EVENT_TYPE)",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            join("mdrfoi.EVENT_TYPE = t.event_type", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code value in VALUES joined with USING",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE EVENT_TYPE = ANY (SELECT code FROM VALUES ('D'), ('IN') AS t(code))",
        [
            filter_(
                "mdrfoi.EVENT_TYPE = ANY (SELECT t.code FROM VALUES ('D'), ('IN') AS t(code))",
                "mdrfoi.EVENT_TYPE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="code values = ANY a subquery over VALUES",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE coalesce(EVENT_TYPE, 'none') = 'D'",
        [
            filter_("COALESCE(mdrfoi.EVENT_TYPE, 'none') = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value compared with the column under coalesce",
    ),
    pytest.param(
        "WITH s AS (SELECT EVENT_TYPE, REPORT_SOURCE_CODE FROM mdrfoi) "
        "SELECT * FROM s PIVOT (count(*) FOR EVENT_TYPE IN ('D' AS deaths, 'IN'))",
        [code("mdrfoi.EVENT_TYPE", "D"), code("mdrfoi.EVENT_TYPE", "IN")],
        ["PIVOT(COUNT(*) FOR EVENT_TYPE IN ('D' AS deaths, 'IN'))"],
        id="code values in the FOR of a PIVOT over a CTE",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE (EVENT_TYPE, REPORT_SOURCE_CODE) = ('D', 'M')",
        [
            filter_(
                "(mdrfoi.EVENT_TYPE, mdrfoi.REPORT_SOURCE_CODE) = ('D', 'M')",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            COUNT_ROWS,
        ],
        [],
        id="code values in a tuple equality",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE EVENT_TYPE = (SELECT 'D') OR (SELECT 'IN') = EVENT_TYPE",
        [
            filter_(
                "mdrfoi.EVENT_TYPE = (SELECT 'D') OR (SELECT 'IN') = mdrfoi.EVENT_TYPE",
                "mdrfoi.EVENT_TYPE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="code values selected by a scalar subquery",
    ),
    pytest.param(
        "WITH codes AS (SELECT 'D' AS code) "
        "SELECT count(*) AS n FROM mdrfoi WHERE EVENT_TYPE = (SELECT code FROM codes)",
        [
            filter_("mdrfoi.EVENT_TYPE = (SELECT codes.code FROM codes)", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value selected by a scalar subquery over a CTE",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE (EVENT_TYPE, REPORT_SOURCE_CODE) = (SELECT 'D', 'M')",
        [
            filter_(
                "(mdrfoi.EVENT_TYPE, mdrfoi.REPORT_SOURCE_CODE) = (SELECT 'D', 'M')",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            COUNT_ROWS,
        ],
        [],
        id="code values in a tuple equality with a subquery",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EVENT_TYPE LIKE 'D' OR EVENT_TYPE ILIKE 'in' "
        "OR EVENT_TYPE NOT LIKE 'D%' OR REPORT_SOURCE_CODE LIKE 'M_'",
        [
            filter_(
                "mdrfoi.EVENT_TYPE LIKE 'D' OR mdrfoi.EVENT_TYPE ILIKE 'in' "
                "OR mdrfoi.EVENT_TYPE NOT LIKE 'D%' OR mdrfoi.REPORT_SOURCE_CODE LIKE 'M_'",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "in"),
            COUNT_ROWS,
        ],
        [],
        id="code values in LIKE and ILIKE without wildcards",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EVENT_TYPE LIKE 'D' ESCAPE '!'",
        [
            filter_("mdrfoi.EVENT_TYPE LIKE 'D' ESCAPE '!'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value in LIKE with ESCAPE",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EVENT_TYPE = 'D' -- deaths\n"
        "OR EVENT_TYPE = 'D' /* mdrfoi.EVENT_TYPE = 'D' (measured): on record */",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D' OR mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value with comments written after it",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "WHERE EVENT_TYPE = CAST('D' AS STRING) OR EVENT_TYPE = 'IN'::string",
        [
            filter_(
                "mdrfoi.EVENT_TYPE = CAST('D' AS STRING) "
                "OR mdrfoi.EVENT_TYPE = CAST('IN' AS STRING)",
                "mdrfoi.EVENT_TYPE",
            ),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_ROWS,
        ],
        [],
        id="code values cast to STRING",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE EVENT_TYPE = upper('d') "
        "OR upper(EVENT_TYPE) = trim(' D ') OR EVENT_TYPE = 'DEA''TH' "
        "OR EVENT_TYPE = 'DE' || 'ATH'",
        [
            filter_(
                "mdrfoi.EVENT_TYPE = UPPER('d') OR UPPER(mdrfoi.EVENT_TYPE) = TRIM(' D ') "
                "OR mdrfoi.EVENT_TYPE = CONCAT('DEA', 'TH') OR mdrfoi.EVENT_TYPE = 'DE' || 'ATH'",
                "mdrfoi.EVENT_TYPE",
            ),
            computed_code("mdrfoi.EVENT_TYPE", "UPPER('d')"),
            computed_code("mdrfoi.EVENT_TYPE", "TRIM(' D ')"),
            computed_code("mdrfoi.EVENT_TYPE", "CONCAT('DEA', 'TH')"),
            computed_code("mdrfoi.EVENT_TYPE", "'DE' || 'ATH'"),
            COUNT_ROWS,
        ],
        [],
        id="code values computed from literals",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m "
        "JOIN (VALUES ('d')) AS t(code) ON m.EVENT_TYPE = upper(t.code)",
        [
            computed_code("mdrfoi.EVENT_TYPE", "UPPER(t.code)"),
            join("mdrfoi.EVENT_TYPE = UPPER(t.code)", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code values computed from a VALUES column",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m "
        "JOIN (VALUES (CAST('D' AS STRING))) AS t(code) ON m.EVENT_TYPE = t.code",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            join("mdrfoi.EVENT_TYPE = t.code", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code value cast to STRING in VALUES",
    ),
    pytest.param(
        "WITH c AS (SELECT CASE WHEN REPORT_SOURCE_CODE = 'M' THEN 'D' ELSE 'IN' END AS code "
        "FROM mdrfoi) SELECT count(*) AS n FROM mdrfoi m JOIN c ON m.EVENT_TYPE = c.code",
        [
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join(
                "mdrfoi.EVENT_TYPE = c.code",
                "mdrfoi.EVENT_TYPE",
                "mdrfoi.REPORT_SOURCE_CODE",
                equated=(),
            ),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code values a CASE in a joined CTE selects",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE btrim(EVENT_TYPE) = 'D'",
        [
            filter_("BTRIM(mdrfoi.EVENT_TYPE) = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="code value compared with the column under btrim",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m JOIN device d "
        "ON btrim(m.MDR_REPORT_KEY) = d.MDR_REPORT_KEY",
        [
            join(
                "BTRIM(mdrfoi.MDR_REPORT_KEY) = device.MDR_REPORT_KEY",
                "device.MDR_REPORT_KEY",
                "mdrfoi.MDR_REPORT_KEY",
            ),
            count_rows("device", "mdrfoi", fanned_out=True),
        ],
        [],
        id="join key under btrim",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi WHERE exists(array('D'), x -> x = EVENT_TYPE) "
        "AND size(filter(array('IN'), (y, i) -> EVENT_TYPE = y)) > 0 "
        "AND exists(array(REPORT_SOURCE_CODE), x -> x = 'M') "
        "AND exists(array('d'), x -> upper(x) = EVENT_TYPE)",
        [
            filter_("EXISTS(ARRAY('D'), x -> x = mdrfoi.EVENT_TYPE)", "mdrfoi.EVENT_TYPE"),
            filter_(
                "SIZE(FILTER(ARRAY('IN'), (y, i) -> mdrfoi.EVENT_TYPE = y)) > 0",
                "mdrfoi.EVENT_TYPE",
            ),
            filter_(
                "EXISTS(ARRAY(mdrfoi.REPORT_SOURCE_CODE), x -> x = 'M')",
                "mdrfoi.REPORT_SOURCE_CODE",
            ),
            filter_("EXISTS(ARRAY('d'), x -> UPPER(x) = mdrfoi.EVENT_TYPE)", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            computed_code("mdrfoi.EVENT_TYPE", "UPPER(x)"),
            COUNT_ROWS,
        ],
        [],
        id="code values compared in a lambda over an array",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi "
        "LATERAL VIEW explode(array('D', 'IN')) t AS code "
        "LATERAL VIEW posexplode(array(REPORT_SOURCE_CODE)) s AS i, source "
        "WHERE EVENT_TYPE = code AND source = 'M'",
        [
            filter_("mdrfoi.EVENT_TYPE = t.code", "mdrfoi.EVENT_TYPE"),
            filter_("s.source = 'M'", "mdrfoi.REPORT_SOURCE_CODE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="code values compared through a LATERAL VIEW of an array",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m JOIN (VALUES ('D'), ('IN')) t ON m.EVENT_TYPE = t.col1",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            join("mdrfoi.EVENT_TYPE = t.col1", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="VALUES column named by its default name",
    ),
    pytest.param(
        "WITH codes AS (VALUES ('D')) "
        "SELECT count(*) AS n FROM mdrfoi m JOIN codes c ON m.EVENT_TYPE = c.col1",
        [
            code("mdrfoi.EVENT_TYPE", "D"),
            join("mdrfoi.EVENT_TYPE = c.col1", "mdrfoi.EVENT_TYPE"),
            count_rows("mdrfoi", fanned_out=True),
        ],
        [],
        id="VALUES column of a CTE named by its default name",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM device WHERE upper(BRAND_NAME) IN "
        "(SELECT upper(BRAND_NAME) FROM device UNION "
        "SELECT upper(DEVICE_REPORT_PRODUCT_CODE) FROM device ORDER BY 1 LIMIT 5)",
        [
            filter_(
                "UPPER(device.BRAND_NAME) IN (SELECT UPPER(device.BRAND_NAME) FROM device UNION "
                "SELECT UPPER(device.DEVICE_REPORT_PRODUCT_CODE) FROM device ORDER BY 1 LIMIT 5)",
                "device.BRAND_NAME",
                "device.DEVICE_REPORT_PRODUCT_CODE",
            ),
            count_rows("device", fanned_out=False),
        ],
        [],
        id="set operation ordered by position in a subquery",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi m WHERE m.EVENT_TYPE = 'D' "
        "UNION ALL SELECT count(*) FROM mdrfoi WHERE EVENT_TYPE = 'D'",
        [
            filter_("mdrfoi.EVENT_TYPE = 'D'", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            COUNT_ROWS,
        ],
        [],
        id="the same filter with and without an alias",
    ),
    pytest.param(
        "SELECT count(*) AS n FROM mdrfoi JOIN mdrfoi USING (MDR_REPORT_KEY)",
        [
            join("USING (MDR_REPORT_KEY)", "mdrfoi.MDR_REPORT_KEY"),
            count_rows("mdrfoi", fanned_out=False),
        ],
        [],
        id="USING self-join of a table written twice without aliases",
    ),
]


@pytest.mark.parametrize(("sql", "calls", "not_extracted"), ALLOWED)
def test_calls(sql: str, calls: list[Call], not_extracted: list[str]):
    extraction = extract_calls(check_statement(sql, SCHEMA), SCHEMA, PROFILE)
    assert extraction == Extraction(tuple(calls), tuple(not_extracted))


@pytest.mark.parametrize("sql", [pytest.param(case.values[0], id=case.id) for case in ALLOWED])
def test_executed_sql_gives_the_same_calls(sql: str):
    tree = check_statement(sql, SCHEMA)
    reparsed = sqlglot.parse_one(executed_sql(tree, SCHEMA), dialect="databricks")
    assert isinstance(reparsed, exp.Query)
    assert extract_calls(reparsed, SCHEMA, PROFILE) == extract_calls(tree, SCHEMA, PROFILE)


@pytest.mark.parametrize(
    ("sql", "executed"),
    [
        (
            "SELECT count(*) FROM mdrfoi AS m JOIN dataset.device AS d "
            "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY -- deaths only\nWHERE m.EVENT_TYPE = 'D'",
            "SELECT COUNT(*) FROM main.dataset.mdrfoi AS m JOIN main.dataset.device AS d "
            "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY WHERE m.EVENT_TYPE = 'D'",
        ),
        (
            "WITH mdrfoi AS (SELECT * FROM mdrfoi WHERE EVENT_TYPE = 'D') "
            "SELECT count(*) FROM MDRFOI",
            "WITH mdrfoi AS (SELECT * FROM main.dataset.mdrfoi WHERE EVENT_TYPE = 'D') "
            "SELECT COUNT(*) FROM MDRFOI",
        ),
        (
            "SELECT FOI_TEXT FROM Main.DATASET.FoiText "
            "WHERE MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM foidevproblem)",
            "SELECT FOI_TEXT FROM main.dataset.foitext "
            "WHERE MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM main.dataset.foidevproblem)",
        ),
    ],
)
def test_executed_sql_names_every_table_fully(sql: str, executed: str):
    assert executed_sql(check_statement(sql, SCHEMA), SCHEMA) == executed


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT 1; DROP TABLE mdrfoi", "exactly one statement"),
        (
            "SELECT count(*) FROM mdrfoi -- the total\n; DELETE FROM device",
            "exactly one statement",
        ),
        ("DROP TABLE mdrfoi", "only a SELECT"),
        ("INSERT INTO mdrfoi SELECT * FROM mdrfoi", "only a SELECT"),
        ("WITH x AS (SELECT * FROM mdrfoi) INSERT INTO device SELECT * FROM x", "only a SELECT"),
        ("CREATE TABLE copy AS SELECT * FROM mdrfoi", "only a SELECT"),
        ("INSERT OVERWRITE TABLE device SELECT * FROM device", "only a SELECT"),
        (
            "MERGE INTO device USING mdrfoi ON device.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY "
            "WHEN MATCHED THEN DELETE",
            "only a SELECT",
        ),
        ("EXECUTE IMMEDIATE 'DROP TABLE mdrfoi'", "only a SELECT"),
        ("SET spark.sql.ansi.enabled = false", "only a SELECT"),
        ("USE CATALOG system", "only a SELECT"),
        ("SELECT * FROM system.access.audit", "outside main.dataset"),
        ("SELECT * FROM samples.nyctaxi.trips", "outside main.dataset"),
        ("SELECT * FROM information_schema.tables", "outside main.dataset"),
        ("SELECT * FROM other.dataset.mdrfoi", "outside main.dataset"),
        ("SELECT * FROM recalls", "unknown table recalls"),
        ("SELECT * FROM IDENTIFIER('mdrfoi')", "is not a table"),
        ("SELECT * FROM read_files('/Volumes/x')", "is not a table"),
        ("SELECT * FROM range(10)", "is not a table"),
        ("SELECT ai_query('model', FOI_TEXT) FROM foitext", "function ai_query"),
        ("SELECT http_request('GET', 'https://example.com') FROM mdrfoi", "function http_request"),
        ("SELECT current_user() FROM mdrfoi", "function current_user"),
        ("SELECT dataset.btrim(FOI_TEXT) FROM foitext", "not a built-in function"),
        ("SELECT dataset.upper(FOI_TEXT) FROM foitext", "not a built-in function"),
        ("SELECT * FROM mdrfoi CROSS JOIN device", "CROSS JOIN"),
        ("SELECT * FROM mdrfoi JOIN device", "^device is not linked to mdrfoi by"),
        ("SELECT * FROM mdrfoi JOIN device ON TRUE", "^device is not linked to mdrfoi by"),
        ("SELECT * FROM mdrfoi, device", "^device is not linked to mdrfoi by"),
        (
            "SELECT count(*) FROM mdrfoi m, device d, patient p "
            "WHERE d.MDR_REPORT_KEY = p.MDR_REPORT_KEY",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi m, device d, patient p, foitext f "
            "WHERE m.MDR_REPORT_KEY = d.MDR_REPORT_KEY AND p.MDR_REPORT_KEY = f.MDR_REPORT_KEY",
            "^patient AS p is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN device d ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY, "
            "patient p, foitext f WHERE p.MDR_REPORT_KEY = f.MDR_REPORT_KEY",
            "^patient AS p is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT * FROM mdrfoi m JOIN device d ON 1 = 1",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT * FROM mdrfoi m JOIN device d ON m.EVENT_TYPE = 'D' AND d.BRAND_NAME = 'X'",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT * FROM mdrfoi m JOIN device d ON m.MDR_REPORT_KEY = m.MDR_REPORT_KEY",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT * FROM mdrfoi m JOIN device d "
            "ON COALESCE(m.EVENT_TYPE, d.MDR_REPORT_KEY) = d.MDR_REPORT_KEY",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi m NATURAL JOIN (SELECT BRAND_NAME FROM device) b",
            "the subquery b is not linked",
        ),
        (
            "SELECT count(*) FROM mdrfoi a, device b JOIN patient c USING (MDR_REPORT_KEY) "
            "WHERE b.BRAND_NAME = c.PATIENT_SEQUENCE_NUMBER",
            "USING or NATURAL JOIN after a comma join",
        ),
        (
            "SELECT count(*) FROM mdrfoi, (VALUES ('D')) AS t(code)",
            "the VALUES list t is not linked",
        ),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = ${x}", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = @x", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = @@x", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = $1", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = ?", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = :event", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = {event}", "parameter"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = '${x}'", "variable substitution"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = '$\\{x}'", "variable substitution"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = '\\u0024{x}'", "variable substitution"),
        ("SELECT `${x}` FROM mdrfoi", "variable substitution"),
        ("SELECT * FROM mdrfoi VERSION AS OF 1", "reads a table version other than the served"),
        ("SELECT * FROM mdrfoi TIMESTAMP AS OF '2026-01-01'", "time travel"),
        ("SELECT * FROM mdrfoi@v1", "time travel"),
        (
            "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r) SELECT * FROM r",
            "WITH RECURSIVE can run without bound",
        ),
        ("SELECT any(EVENT_TYPE = 'D') AS has_death FROM mdrfoi", "only before a subquery"),
        ("SELECT * FROM mdrfoi WHERE EVENT_TYPE = ANY ('D', 'IN')", "only before a subquery"),
        ("SELECT TRANSFORM(*) USING 'sh -c id' AS (out) FROM mdrfoi", "TRANSFORM"),
        (
            "SELECT TRANSFORM(MDR_REPORT_KEY) ROW FORMAT DELIMITED FIELDS TERMINATED BY ',' "
            "USING 'cat' AS (k) FROM mdrfoi",
            "TRANSFORM",
        ),
        (
            "SELECT k FROM (SELECT TRANSFORM(MDR_REPORT_KEY) USING 'cat' AS (k) FROM mdrfoi) t",
            "TRANSFORM",
        ),
        ("SELECT MAP(MDR_REPORT_KEY) USING 'cat' AS (k) FROM mdrfoi", "does not parse"),
        ("SELECT map(1) FROM mdrfoi", "does not parse"),
        ("SELECT " + "(" * 3000 + "1" + ")" * 3000 + " FROM mdrfoi", "does not parse"),
        (
            "WITH x AS (SELECT EVENT_TYPE FROM mdrfoi) SELECT * FROM x WHERE EXISTS "
            "(WITH x AS (SELECT BRAND_NAME AS EVENT_TYPE FROM device) SELECT 1 FROM x)",
            "CTE name x is defined twice",
        ),
        (
            "SELECT (SELECT count(*) FROM (WITH x AS (SELECT * FROM device) SELECT * FROM x) s) "
            "AS a, (WITH X AS (SELECT * FROM mdrfoi) SELECT count(*) FROM X) AS b",
            "CTE name x is defined twice",
        ),
        (
            "SELECT count(*) FROM mdrfoi, device PIVOT (count(*) FOR BRAND_NAME IN ('a')) "
            "AS mdrfoi",
            "two sources of one SELECT are named mdrfoi",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN device PIVOT (count(*) FOR BRAND_NAME IN ('a')) "
            "AS m ON true",
            "two sources of one SELECT are named m",
        ),
        (
            "SELECT count(*) FROM mdrfoi UNPIVOT (v FOR c IN (EVENT_TYPE, REPORT_SOURCE_CODE)) "
            "AS u, device UNPIVOT (v FOR c IN (BRAND_NAME)) AS u",
            "two sources of one SELECT are named u",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN device d "
            "ON left(m.MDR_REPORT_KEY, 0) = left(d.MDR_REPORT_KEY, 0)",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi "
            "LATERAL VIEW explode((SELECT collect_list(1) FROM device)) t AS k",
            "explode of a subquery",
        ),
        (
            "SELECT count(*) FROM mdrfoi LATERAL VIEW explode("
            "(SELECT collect_list(mdrfoi.MDR_REPORT_KEY) FROM device AS mdrfoi)) t AS k",
            "explode of a subquery",
        ),
        (
            "SELECT explode((SELECT collect_list(MDR_REPORT_KEY) FROM device)) FROM mdrfoi",
            "explode of a subquery",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN device d "
            "ON trim(BOTH m.MDR_REPORT_KEY FROM m.MDR_REPORT_KEY) = "
            "trim(BOTH d.MDR_REPORT_KEY FROM d.MDR_REPORT_KEY)",
            "^device AS d is not linked to mdrfoi AS m by",
        ),
        ("SELECT USER FROM mdrfoi", "^USER is not a column"),
        (
            "SELECT count(*) FROM MDRFOI M JOIN Device ON 1 = 1",
            "^Device is not linked to MDRFOI AS M",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN (SELECT MDR_REPORT_KEY FROM device) ON 1 = 1",
            r"^the subquery \(SELECT MDR_REPORT_KEY FROM device\) is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi m JOIN (VALUES ('D')) ON 1 = 1",
            r"^VALUES \('D'\) is not linked to mdrfoi AS m by",
        ),
        (
            "SELECT count(*) FROM mdrfoi M, device PIVOT (count(*) FOR BRAND_NAME IN ('a')) AS M",
            "two sources of one SELECT are named M;",
        ),
        ("SELECT decode(EVENT_TYPE, 'D', 'death') FROM mdrfoi", "^function decode is not allowed"),
        ("SELECT count(*) AS n FROM mdrfoi HAVING user = 'x'", "user is not a column"),
        ("SELECT count(*) FROM mdrfoi WHERE MDR_REPORT_KEY = user", "user is not a column"),
        (
            "SELECT count(*) FROM mdrfoi WHERE EXISTS "
            "(SELECT 1 FROM device WHERE BRAND_NAME = user)",
            "user is not a column",
        ),
        ("SELECT upper(BRAND_NAME) FROM device ORDER BY _col_0", "^_col_0 is not a column"),
        (
            "SELECT upper(BRAND_NAME) FROM device UNION SELECT upper(BRAND_NAME) FROM device "
            "ORDER BY _col_0",
            "^_col_0 is not a column",
        ),
        (
            "SELECT upper(BRAND_NAME), count(*) FROM device GROUP BY 1 HAVING _col_1 > 1",
            "^_col_1 is not a column",
        ),
        (
            "SELECT count(*) FROM (SELECT upper(BRAND_NAME) FROM device) WHERE _col_0 = 'x'",
            "^_col_0 is not a column",
        ),
        (
            "WITH c AS (SELECT upper(BRAND_NAME) FROM device) "
            "SELECT count(*) FROM c WHERE c._col_0 = 'x'",
            "^_col_0 is not a column",
        ),
        (
            "SELECT count(*) FROM mdrfoi "
            "JOIN mdrfoi ON mdrfoi.MDR_REPORT_KEY = mdrfoi.MDR_REPORT_KEY",
            "^two sources of one SELECT are named mdrfoi;",
        ),
        (
            "SELECT count(*) FROM mdrfoi WHERE upper(EVENT_TYPE) COLLATE UTF8_LCASE = 'd'",
            "^function collate is not allowed$",
        ),
        ("SELECT count(*) FROM mdrfoi, mdrfoi", "^two sources of one SELECT are named mdrfoi;"),
    ],
)
def test_refused(sql: str, reason: str):
    with pytest.raises(Refused, match=reason):
        check_statement(sql, SCHEMA)
