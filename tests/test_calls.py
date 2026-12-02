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
    schema="maude",
    tables={
        "mdrfoi": (
            "MDR_REPORT_KEY",
            "DATE_RECEIVED",
            "DATE_OF_EVENT",
            "EVENT_TYPE",
            "REPORT_SOURCE_CODE",
        ),
        "device": ("MDR_REPORT_KEY", "DEVICE_REPORT_PRODUCT_CODE", "BRAND_NAME"),
        "patient": ("MDR_REPORT_KEY", "PATIENT_SEQUENCE_NUMBER", "SEQUENCE_NUMBER_OUTCOME"),
        "foitext": ("MDR_REPORT_KEY", "TEXT_TYPE_CODE", "FOI_TEXT"),
        "foidevproblem": ("MDR_REPORT_KEY", "DEVICE_PROBLEM_CODE"),
        "patientproblemcode": ("MDR_REPORT_KEY", "PATIENT_SEQUENCE_NO", "PROBLEM_CODE"),
    },
)

PROFILE = Profile(
    dates=frozenset({"mdrfoi.DATE_RECEIVED", "mdrfoi.DATE_OF_EVENT"}),
    coded=frozenset(
        {
            "mdrfoi.EVENT_TYPE",
            "mdrfoi.REPORT_SOURCE_CODE",
            "foitext.TEXT_TYPE_CODE",
            "foidevproblem.DEVICE_PROBLEM_CODE",
        }
    ),
    unique=frozenset({"mdrfoi.MDR_REPORT_KEY"}),
)


def filter_(sql: str, *columns: str) -> Call:
    return Call("filter", columns, sql)


def code(column: str, value: str) -> Call:
    return Call("code meaning", (column,), f"'{value}'", value=value)


def join(sql: str, *columns: str, join_type: str = "inner") -> Call:
    return Call("join", columns, sql, join_type=join_type)


def date(sql: str, *columns: str) -> Call:
    return Call("date", columns, sql)


def counting(sql: str, *columns: str, fanned_out: bool) -> Call:
    return Call("counting", columns, sql, fanned_out=fanned_out)


COUNT_REPORTS = counting("COUNT(*)", fanned_out=False)
REPORT_KEY_JOIN = join(
    "mdrfoi.MDR_REPORT_KEY = device.MDR_REPORT_KEY",
    "device.MDR_REPORT_KEY",
    "mdrfoi.MDR_REPORT_KEY",
)

ALLOWED = [
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE REPORT_SOURCE_CODE = 'M'",
        [
            filter_("mdrfoi.REPORT_SOURCE_CODE = 'M'", "mdrfoi.REPORT_SOURCE_CODE"),
            code("mdrfoi.REPORT_SOURCE_CODE", "M"),
            COUNT_REPORTS,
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
            COUNT_REPORTS,
        ],
        [],
        id="ANDs split, an OR kept whole",
    ),
    pytest.param(
        "select event_type, count(*) from Maude.MDRFOI where event_type in ('D', 'IN') "
        "group by event_type",
        [
            filter_("mdrfoi.EVENT_TYPE IN ('D', 'IN')", "mdrfoi.EVENT_TYPE"),
            code("mdrfoi.EVENT_TYPE", "D"),
            code("mdrfoi.EVENT_TYPE", "IN"),
            COUNT_REPORTS,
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
            COUNT_REPORTS,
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
            COUNT_REPORTS,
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
                "device.MDR_REPORT_KEY IN (SELECT foidevproblem.MDR_REPORT_KEY AS mdr_report_key "
                "FROM main.maude.foidevproblem AS foidevproblem "
                "WHERE foidevproblem.DEVICE_PROBLEM_CODE = '2993')",
                "device.MDR_REPORT_KEY",
                "foidevproblem.DEVICE_PROBLEM_CODE",
                "foidevproblem.MDR_REPORT_KEY",
            ),
            code("foidevproblem.DEVICE_PROBLEM_CODE", "2993"),
            COUNT_REPORTS,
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
            counting("COUNT(*)", fanned_out=True),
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
            COUNT_REPORTS,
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
            COUNT_REPORTS,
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
            COUNT_REPORTS,
        ],
        [],
        id="date by to_date",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi WHERE DATE_RECEIVED LIKE '%/2026'",
        [
            filter_("mdrfoi.DATE_RECEIVED LIKE '%/2026'", "mdrfoi.DATE_RECEIVED"),
            date("mdrfoi.DATE_RECEIVED LIKE '%/2026'", "mdrfoi.DATE_RECEIVED"),
            COUNT_REPORTS,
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
            COUNT_REPORTS,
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
            counting("COUNT(*)", fanned_out=True),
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
                "COUNT(DISTINCT mdrfoi.MDR_REPORT_KEY)", "mdrfoi.MDR_REPORT_KEY", fanned_out=True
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
            COUNT_REPORTS,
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
            counting("COUNT(*)", fanned_out=True),
        ],
        [],
        id="comma join with a WHERE equality",
    ),
    pytest.param(
        "SELECT count(*) AS reports FROM mdrfoi AS m "
        "JOIN device AS d ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY WHERE MDR_REPORT_KEY = '1'",
        [REPORT_KEY_JOIN, counting("COUNT(*)", fanned_out=True)],
        ["mdr_report_key = '1'"],
        id="ambiguous column",
    ),
]


@pytest.mark.parametrize(("sql", "calls", "not_extracted"), ALLOWED)
def test_calls(sql: str, calls: list[Call], not_extracted: list[str]):
    extraction = extract_calls(check_statement(sql, SCHEMA), SCHEMA, PROFILE)
    assert extraction == Extraction(tuple(calls), tuple(not_extracted))


@pytest.mark.parametrize(("sql", "calls", "not_extracted"), ALLOWED)
def test_executed_sql_gives_the_same_calls(sql: str, calls: list[Call], not_extracted: list[str]):
    tree = check_statement(sql, SCHEMA)
    reparsed = sqlglot.parse_one(executed_sql(tree, SCHEMA), dialect="databricks")
    assert isinstance(reparsed, exp.Query)
    assert extract_calls(reparsed, SCHEMA, PROFILE) == extract_calls(tree, SCHEMA, PROFILE)


@pytest.mark.parametrize(
    ("sql", "executed"),
    [
        (
            "SELECT count(*) FROM mdrfoi AS m JOIN maude.device AS d "
            "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY -- deaths only\nWHERE m.EVENT_TYPE = 'D'",
            "SELECT COUNT(*) FROM main.maude.mdrfoi AS m JOIN main.maude.device AS d "
            "ON m.MDR_REPORT_KEY = d.MDR_REPORT_KEY WHERE m.EVENT_TYPE = 'D'",
        ),
        (
            "WITH mdrfoi AS (SELECT * FROM mdrfoi WHERE EVENT_TYPE = 'D') "
            "SELECT count(*) FROM MDRFOI",
            "WITH mdrfoi AS (SELECT * FROM main.maude.mdrfoi WHERE EVENT_TYPE = 'D') "
            "SELECT COUNT(*) FROM MDRFOI",
        ),
        (
            "SELECT FOI_TEXT FROM Main.MAUDE.FoiText "
            "WHERE MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM foidevproblem)",
            "SELECT FOI_TEXT FROM main.maude.foitext "
            "WHERE MDR_REPORT_KEY IN (SELECT MDR_REPORT_KEY FROM main.maude.foidevproblem)",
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
        ("SELECT * FROM system.access.audit", "outside main.maude"),
        ("SELECT * FROM samples.nyctaxi.trips", "outside main.maude"),
        ("SELECT * FROM information_schema.tables", "outside main.maude"),
        ("SELECT * FROM other.maude.mdrfoi", "outside main.maude"),
        ("SELECT * FROM recalls", "unknown table recalls"),
        ("SELECT * FROM IDENTIFIER('mdrfoi')", "is not a table"),
        ("SELECT * FROM read_files('/Volumes/x')", "is not a table"),
        ("SELECT * FROM range(10)", "is not a table"),
        ("SELECT ai_query('model', FOI_TEXT) FROM foitext", "function ai_query"),
        ("SELECT http_request('GET', 'https://example.com') FROM mdrfoi", "function http_request"),
        ("SELECT current_user() FROM mdrfoi", "function current_user"),
        ("SELECT maude.btrim(FOI_TEXT) FROM foitext", "not a built-in function"),
        ("SELECT maude.upper(FOI_TEXT) FROM foitext", "not a built-in function"),
        ("SELECT * FROM mdrfoi CROSS JOIN device", "CROSS JOIN"),
        ("SELECT * FROM mdrfoi JOIN device", "has no condition"),
        ("SELECT * FROM mdrfoi, device", "comma join"),
    ],
)
def test_refused(sql: str, reason: str):
    with pytest.raises(Refused, match=reason):
        check_statement(sql, SCHEMA)
