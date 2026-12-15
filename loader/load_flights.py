# Databricks notebook source
# Loads the BTS Marketing Carrier On-Time Performance monthly files into Unity Catalog: one typed
# table of flights (every published column, one row per flight), three lookup tables, the table
# list with column types the statement check allows, and the measured profile of every column.
#
# Widgets: catalog, schema, volume (the zips sit in /Volumes/<catalog>/<schema>/<volume>/zips/ and
# the lookup files in lookups/) and months (comma-separated like 2025_1,2026_9 to run only those
# months, for a trial run; empty runs all of them). A trial run replaces the flights table and
# out/ with only those months: load all of them before serving the gate.
# Outputs in the volume: files/ (the extracted CSVs), out/flights.json (the table list and column
# types), out/ledger.jsonl (the measured profile) and out/report.txt (the load checks).
#
# The monthly CSVs are read as text into a staging table first. The checks run there, over every
# month, before the typed table replaces anything: header, row count per month, the trailing empty
# field, Duplicate, and that each value survives its cast. The staging table is dropped at the end.
# An empty value, bare or written "", is NULL in every table.

import json
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from databricks.sdk.runtime import dbutils, spark

# COMMAND ----------

dbutils.widgets.text("catalog", "")
dbutils.widgets.text("schema", "")
dbutils.widgets.text("volume", "")
dbutils.widgets.text("months", "")

IDENTIFIER = re.compile(r"^[A-Za-z0-9_]+$")
CATALOG, SCHEMA, VOLUME = (dbutils.widgets.get(n) for n in ("catalog", "schema", "volume"))
for widget_name, widget_value in (("catalog", CATALOG), ("schema", SCHEMA), ("volume", VOLUME)):
    if not IDENTIFIER.match(widget_value):
        raise ValueError(f"widget {widget_name} must be a plain identifier, got {widget_value!r}")

ROOT = Path(f"/Volumes/{CATALOG}/{SCHEMA}/{VOLUME}")
ZIPS, LOOKUPS, FILES, OUT = ROOT / "zips", ROOT / "lookups", ROOT / "files", ROOT / "out"
FILES.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)

# Rows per monthly file, "<year>_<month>" -> count.
EXPECTED_ROWS = {
    "2025_1": 599013,
    "2025_2": 559577,
    "2025_3": 664932,
    "2025_4": 644084,
    "2025_5": 667586,
    "2025_6": 674179,
    "2025_7": 696049,
    "2025_8": 666242,
    "2025_9": 621601,
    "2025_10": 668332,
    "2025_11": 630188,
    "2025_12": 644987,
    "2026_1": 602953,
    "2026_2": 568789,
    "2026_3": 675500,
    "2026_4": 660674,
    "2026_5": 677208,
    "2026_6": 671781,
    "2026_7": 697754,
    "2026_8": 673065,
    "2026_9": 630177,
}
TOTAL_ROWS = 13_594_671

requested = [m.strip() for m in dbutils.widgets.get("months").split(",") if m.strip()]
unknown = sorted(set(requested) - set(EXPECTED_ROWS))
if unknown:
    raise ValueError(f"unknown months {unknown}; known: {list(EXPECTED_ROWS)}")
TO_RUN = [m for m in EXPECTED_ROWS if not requested or m in requested]
ALL_MONTHS = len(TO_RUN) == len(EXPECTED_ROWS)
if ALL_MONTHS and sum(EXPECTED_ROWS.values()) != TOTAL_ROWS:
    raise ValueError("the monthly row counts do not add up to the total")

# The lookup files are Latin-1: L_AIRPORT.csv holds a 0xCD byte, which is not valid UTF-8.
LOOKUP_ENCODING = "ISO-8859-1"
LOOKUP_TABLES = {
    "carriers": "L_UNIQUE_CARRIERS.csv",
    "airports": "L_AIRPORT.csv",
    "cancellation_codes": "L_CANCELLATION.csv",
}
FLIGHTS, STAGE = "flights", "flights_as_published"

# COMMAND ----------

# The published columns in file order. The file's header spells one name with a trailing space and
# ends with a comma, so a last empty field follows these.
PUBLISHED_NAMES = (
    """
    Year Quarter Month DayofMonth DayOfWeek FlightDate Marketing_Airline_Network
    Operated_or_Branded_Code_Share_Partners DOT_ID_Marketing_Airline IATA_Code_Marketing_Airline
    Flight_Number_Marketing_Airline Originally_Scheduled_Code_Share_Airline
    DOT_ID_Originally_Scheduled_Code_Share_Airline IATA_Code_Originally_Scheduled_Code_Share_Airline
    Flight_Num_Originally_Scheduled_Code_Share_Airline Operating_Airline DOT_ID_Operating_Airline
    IATA_Code_Operating_Airline Tail_Number Flight_Number_Operating_Airline
    OriginAirportID OriginAirportSeqID OriginCityMarketID Origin OriginCityName OriginState
    OriginStateFips OriginStateName OriginWac
    DestAirportID DestAirportSeqID DestCityMarketID Dest DestCityName DestState
    DestStateFips DestStateName DestWac
    CRSDepTime DepTime DepDelay DepDelayMinutes DepDel15 DepartureDelayGroups DepTimeBlk TaxiOut
    WheelsOff WheelsOn TaxiIn CRSArrTime ArrTime ArrDelay ArrDelayMinutes ArrDel15
    ArrivalDelayGroups ArrTimeBlk Cancelled CancellationCode Diverted CRSElapsedTime
    ActualElapsedTime AirTime Flights Distance DistanceGroup CarrierDelay WeatherDelay NASDelay
    SecurityDelay LateAircraftDelay FirstDepTime TotalAddGTime LongestAddGTime DivAirportLandings
    DivReachedDest DivActualElapsedTime DivArrDelay DivDistance
    """.split()
    + [
        f"Div{n}{part}"
        for n in range(1, 6)
        for part in (
            "Airport",
            "AirportID",
            "AirportSeqID",
            "WheelsOn",
            "TotalGTime",
            "LongestGTime",
            "WheelsOff",
            "TailNum",
        )
    ]
    + ["Duplicate"]
)
if len(PUBLISHED_NAMES) != 119 or len(set(PUBLISHED_NAMES)) != 119:
    raise ValueError(f"expected 119 distinct column names, got {len(PUBLISHED_NAMES)}")
HEADER_LINE = (
    ",".join(f'"{n} "' if n == "Operating_Airline" else f'"{n}"' for n in PUBLISHED_NAMES) + ","
)
TRAILING = "_end"

DATE_COLUMN = "FlightDate"
# Whole numbers by definition: INT, and the load fails if a value is not one. The flags are 0 or 1.
FLAGS = ["DepDel15", "ArrDel15", "Cancelled", "Diverted", "DivReachedDest"]
INT_CODES = [
    "Year",
    "Quarter",
    "Month",
    "DayofMonth",
    "DayOfWeek",
    "DepartureDelayGroups",
    "ArrivalDelayGroups",
    "DistanceGroup",
    "DivAirportLandings",
    *FLAGS,
]
# Numbers whose type follows the values: INT when every value is whole, DOUBLE otherwise.
MEASURES = [
    "DepDelay",
    "DepDelayMinutes",
    "TaxiOut",
    "TaxiIn",
    "ArrDelay",
    "ArrDelayMinutes",
    "CRSElapsedTime",
    "ActualElapsedTime",
    "AirTime",
    "Flights",
    "Distance",
    "CarrierDelay",
    "WeatherDelay",
    "NASDelay",
    "SecurityDelay",
    "LateAircraftDelay",
    "TotalAddGTime",
    "LongestAddGTime",
    "DivActualElapsedTime",
    "DivArrDelay",
    "DivDistance",
    *[f"Div{n}{part}" for n in range(1, 6) for part in ("TotalGTime", "LongestGTime")],
]
# Local clock times, kept as the published four-digit hhmm text.
CLOCK_TIMES = [
    "CRSDepTime",
    "DepTime",
    "WheelsOff",
    "WheelsOn",
    "CRSArrTime",
    "ArrTime",
    "FirstDepTime",
    *[f"Div{n}WheelsOn" for n in range(1, 6)],
    *[f"Div{n}WheelsOff" for n in range(1, 6)],
]
NUMERIC = INT_CODES + MEASURES
if len(set(NUMERIC)) != len(NUMERIC) or not set(NUMERIC) <= set(PUBLISHED_NAMES):
    raise ValueError("the numeric column lists overlap or name a column the file lacks")

CODED_MAX_DISTINCT = 50
# approx_count_distinct can read a little off; candidates up to this get an exact value count.
CODED_CANDIDATE_MAX_APPROX = 75
DATE_FORMAT = "yyyy-MM-dd"

REPORT = OUT / "report.txt"
REPORT_LINES: list[str] = []


def report(line: str = "") -> None:
    """Print a line and rewrite the report file (volume files take no appends)."""
    print(line)
    REPORT_LINES.append(line)
    REPORT.write_text("\n".join(REPORT_LINES) + "\n")


def fq(table: str) -> str:
    return f"{CATALOG}.{SCHEMA}.{table}"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def pct(share: float) -> str:
    if 0 < share < 0.001:
        return "<0.1%"
    if 0.999 < share < 1:
        return ">99.9%"
    return f"{share:.1%}"


def distinct_values(n: int) -> str:
    return f"{n:,} distinct value" + ("" if n == 1 else "s")


def sql_str(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def read_csv(path: Path | str, columns: list[str], encoding: str = "UTF-8") -> str:
    """SQL reading a quoted, comma-separated file with a header as text, failing on a bad row."""
    ddl = ", ".join(f"`{c}` STRING" for c in columns)
    return (
        f"read_files({sql_str(str(path))}, format => 'csv', schema => {sql_str(ddl)}, "
        "header => true, sep => ',', quote => '\"', escape => '\"', mode => 'FAILFAST', "
        f"schemaEvolutionMode => 'none', encoding => {sql_str(encoding)})"
    )


def describe(table: str) -> dict[str, str]:
    columns = {}
    for r in spark.sql(f"DESCRIBE TABLE {fq(table)}").collect():
        if not r.col_name or r.col_name.startswith("#"):
            break
        columns[r.col_name] = r.data_type.upper()
    return columns


report(f"flights load started {now()}; months this run: {', '.join(TO_RUN)}")

# COMMAND ----------


def extract(ym: str) -> str:
    """Copy the zip's CSV into files/<ym>.csv (a copy of the right size is kept) and check its
    header; returns a report line."""
    zip_path = ZIPS / f"mkt_{ym}.zip"
    dest = FILES / f"{ym}.csv"
    with zipfile.ZipFile(zip_path) as zf:
        members = [m for m in zf.infolist() if m.filename.lower().endswith(".csv")]
        if len(members) != 1:
            raise ValueError(f"{zip_path.name} holds {len(members)} CSV files, expected 1")
        member = members[0]
        kept = dest.exists() and dest.stat().st_size == member.file_size
        if not kept:
            with zf.open(member) as src, dest.open("wb") as out:
                while chunk := src.read(16 * 1024 * 1024):
                    out.write(chunk)
        size = dest.stat().st_size
        if size != member.file_size:
            raise RuntimeError(f"{dest} has {size} bytes, zip says {member.file_size}")
    with dest.open("rb") as f:
        first = f.readline().decode("utf-8").rstrip("\r\n")
    if first != HEADER_LINE:
        raise ValueError(f"{dest.name} header is not the expected 120 fields: {first[:300]!r}")
    return f"{member.filename}: {member.file_size:,} bytes{' (kept)' if kept else ''}, header ok"


with ThreadPoolExecutor(max_workers=4) as pool:
    for ym, line in zip(TO_RUN, pool.map(extract, TO_RUN), strict=True):
        report(f"zip mkt_{ym}.zip -> {line}")

# COMMAND ----------

# Stage the months as text, one table: the 119 published columns, the trailing empty field and the
# file's month.
STAGE_COLUMNS = [*PUBLISHED_NAMES, TRAILING]
spark.sql(
    f"CREATE OR REPLACE TABLE {fq(STAGE)} ("
    + ", ".join(f"`{c}` STRING" for c in [*STAGE_COLUMNS, "_month"])
    + ")"
)
select_list = ", ".join(f"`{c}`" for c in STAGE_COLUMNS)
for ym in TO_RUN:
    spark.sql(
        f"INSERT INTO {fq(STAGE)} SELECT {select_list}, '{ym}' AS _month "
        f"FROM {read_csv(FILES / f'{ym}.csv', STAGE_COLUMNS)}"
    )

report()
report("== row counts per month file")
month_rows = {
    r._month: r.n
    for r in spark.sql(f"SELECT _month, count(*) AS n FROM {fq(STAGE)} GROUP BY _month").collect()
}
mismatched = []
for ym in TO_RUN:
    got = month_rows.get(ym, 0)
    flag = "" if got == EXPECTED_ROWS[ym] else f"  <- expected {EXPECTED_ROWS[ym]:,}"
    report(f"  {ym}: {got:,}{flag}")
    if got != EXPECTED_ROWS[ym]:
        mismatched.append(ym)
if mismatched:
    raise ValueError(f"row count differs from the published count for months {mismatched}")
staged = sum(month_rows.values())
report(f"  total {staged:,}" + (f" (published {TOTAL_ROWS:,})" if ALL_MONTHS else ""))
if ALL_MONTHS and staged != TOTAL_ROWS:
    raise ValueError(f"staged {staged:,} rows, published total is {TOTAL_ROWS:,}")

# COMMAND ----------

# Check every value over the whole staging table, then settle the types.
check_select = ["count(*) AS rows"]
check_select += [
    "count_if(`Duplicate` IS DISTINCT FROM 'N') AS not_n",
    f"count(NULLIF(`{TRAILING}`, '')) AS trailing_values",
    "count_if(try_cast(`Year` AS INT) IS DISTINCT FROM try_cast(split(_month, '_')[0] AS INT) "
    "OR try_cast(`Month` AS INT) IS DISTINCT FROM try_cast(split(_month, '_')[1] AS INT)) "
    "AS outside_file_month",
]
for i, c in enumerate(PUBLISHED_NAMES):
    q = f"`{c}`"
    check_select.append(f"count(NULLIF({q}, '')) AS c{i}_present")
    if c == DATE_COLUMN:
        check_select.append(f"count(try_to_date({q}, '{DATE_FORMAT}')) AS c{i}_parsed")
    elif c in NUMERIC:
        num = f"try_cast({q} AS DOUBLE)"
        check_select += [
            f"count({num}) AS c{i}_parsed",
            f"count_if({num} != floor({num})) AS c{i}_fractional",
            f"count_if({num} NOT IN (0, 1)) AS c{i}_not_flag",
        ]
    elif c in CLOCK_TIMES:
        check_select.append(
            f"count_if(NULLIF({q}, '') IS NOT NULL AND NOT {q} RLIKE '^[0-9]{{4}}$')"
            f" AS c{i}_not_hhmm"
        )
checks = spark.sql(f"SELECT {', '.join(check_select)} FROM {fq(STAGE)}").collect()[0].asDict()

report()
report("== staged values")
report(f"  Duplicate is not 'N': {checks['not_n']:,} rows")
report(f"  values in the trailing empty field: {checks['trailing_values']:,}")
report(f"  rows whose Year and Month are not their file's month: {checks['outside_file_month']:,}")
problems = []
if checks["not_n"]:
    problems.append(f"{checks['not_n']:,} rows have Duplicate other than 'N'")
if checks["trailing_values"]:
    problems.append(f"{checks['trailing_values']:,} rows have a value in the trailing field")
TYPES: dict[str, str] = {}
for i, c in enumerate(PUBLISHED_NAMES):
    present = checks[f"c{i}_present"]
    if c == DATE_COLUMN:
        TYPES[c] = "DATE"
        unparsed = present - checks[f"c{i}_parsed"]
        if unparsed:
            problems.append(f"{c}: {unparsed:,} values are not {DATE_FORMAT}")
    elif c in NUMERIC:
        unparsed = present - checks[f"c{i}_parsed"]
        if unparsed:
            problems.append(f"{c}: {unparsed:,} values are not numbers")
        fractional = checks[f"c{i}_fractional"]
        if c in INT_CODES:
            TYPES[c] = "INT"
            if fractional:
                problems.append(f"{c}: {fractional:,} values are not whole numbers")
        else:
            # A column with no values gives no evidence of whole numbers.
            TYPES[c] = "INT" if present and not fractional else "DOUBLE"
        if c in FLAGS and checks[f"c{i}_not_flag"]:
            problems.append(f"{c}: {checks[f'c{i}_not_flag']:,} values are not 0 or 1")
    else:
        TYPES[c] = "STRING"
        if c in CLOCK_TIMES and checks[f"c{i}_not_hhmm"]:
            report(f"  clock time {c}: {checks[f'c{i}_not_hhmm']:,} values are not four digits")
if problems:
    raise ValueError("staged values do not survive the typing: " + "; ".join(problems))
type_counts = {t: list(TYPES.values()).count(t) for t in ("INT", "DOUBLE", "DATE", "STRING")}
report(f"  types: {type_counts}")
for c in MEASURES:
    report(f"  measure {c}: {TYPES[c]}")


def typed_expr(c: str) -> str:
    q = f"`{c}`"
    match TYPES[c]:
        case "STRING":
            return f"NULLIF({q}, '') AS {q}"
        case "DATE":
            return f"try_to_date({q}, '{DATE_FORMAT}') AS {q}"
        case "INT":
            return f"CAST(try_cast({q} AS DOUBLE) AS INT) AS {q}"
        case _:
            return f"try_cast({q} AS DOUBLE) AS {q}"


spark.sql(
    f"CREATE OR REPLACE TABLE {fq(FLIGHTS)} AS SELECT "
    + ", ".join(typed_expr(c) for c in PUBLISHED_NAMES)
    + f" FROM {fq(STAGE)}"
)

# COMMAND ----------

# The typed table against the published counts and against what was staged.
described = describe(FLIGHTS)
if list(described) != PUBLISHED_NAMES or described != {c: TYPES[c] for c in PUBLISHED_NAMES}:
    raise ValueError(f"{FLIGHTS} columns or types differ from the plan: {described}")
table_months = {
    f"{r.Year}_{r.Month}": r.n
    for r in spark.sql(
        f"SELECT Year, Month, count(*) AS n FROM {fq(FLIGHTS)} GROUP BY Year, Month"
    ).collect()
}
report()
report("== flights table, rows per Year and Month")
bad_months = []
for ym in TO_RUN:
    got = table_months.get(ym, 0)
    flag = "" if got == EXPECTED_ROWS[ym] else f"  <- expected {EXPECTED_ROWS[ym]:,}"
    report(f"  {ym}: {got:,}{flag}")
    if got != EXPECTED_ROWS[ym]:
        bad_months.append(ym)
extra = sorted(set(table_months) - set(TO_RUN))
if bad_months or extra:
    raise ValueError(f"table rows differ from the published counts: {bad_months}, extra {extra}")
report(f"  total {sum(table_months.values()):,}")

# COMMAND ----------

for table, file_name in LOOKUP_TABLES.items():
    path = LOOKUPS / file_name
    spark.sql(
        f"CREATE OR REPLACE TABLE {fq(table)} AS SELECT NULLIF(code, '') AS code, "
        "NULLIF(description, '') AS description FROM "
        + read_csv(path, ["code", "description"], LOOKUP_ENCODING)
    )
    file_rows = len(path.read_text(encoding=LOOKUP_ENCODING).splitlines()) - 1
    rows = spark.sql(f"SELECT count(*) AS n FROM {fq(table)}").collect()[0].n
    report(f"lookup {table}: {rows:,} rows vs file lines minus header {file_rows:,}")
    if rows != file_rows:
        raise ValueError(f"{table} has {rows:,} rows, its file has {file_rows:,} lines of data")

# COMMAND ----------


def ledger_row(subject: str, statement: str, facts: dict, source: str, at: str) -> dict:
    return {
        "subject": subject,
        "kind": "measured",
        "statement": statement,
        "facts": facts,
        "source": source,
        "measured_at": at,
    }


NUMBER_TYPES = ("INT", "DOUBLE")


def column_exprs(c: str, t: str, *, key: bool) -> list[tuple[str, str]]:
    """(name, expression) pairs measured for one column; shared by the pass and the ledger."""
    q = f"`{c}`"
    exprs = [("non_null", f"count({q})"), ("approx_distinct", f"approx_count_distinct({q})")]
    if key:
        exprs.append(("distinct", f"count(DISTINCT {q})"))
    if t == "DATE" or t in NUMBER_TYPES:
        exprs += [("min", f"min({q})"), ("max", f"max({q})")]
    return exprs


def column_source(table: str, c: str, t: str, *, key: bool) -> str:
    exprs = [("rows", "count(*)"), *column_exprs(c, t, key=key)]
    select = ", ".join(f"{e} AS {n}" for n, e in exprs)
    return f"SELECT {select} FROM {fq(table)}"


def values_source(table: str, c: str) -> str:
    return (
        f"SELECT CAST(`{c}` AS STRING) AS value, count(*) AS rows FROM {fq(table)} GROUP BY `{c}`"
    )


def value_counts(table: str, columns: list[str]) -> dict[str, list[tuple[str | None, int]]]:
    """Exact value counts for the coded candidates, in one narrow pass over just those columns."""
    if not columns:
        return {}
    pairs = ", ".join(f"'{c}', CAST(`{c}` AS STRING)" for c in columns)
    rows = spark.sql(
        f"SELECT col, val, count(*) AS n FROM (SELECT stack({len(columns)}, {pairs}) AS (col, val)"
        f" FROM {fq(table)}) GROUP BY col, val"
    ).collect()
    counts: dict[str, list[tuple[str | None, int]]] = {c: [] for c in columns}
    for r in rows:
        counts[r.col].append((r.val, r.n))
    for c in columns:
        counts[c].sort(key=lambda vn: (-vn[1], "" if vn[0] is None else vn[0]))
    return counts


def profile(
    table: str,
    types: dict[str, str],
    *,
    coded_ok: set[str],
    keys: set[str],
    dates: dict[str, tuple[float, str]],
    staged: dict[str, int],
) -> list[dict]:
    """Measure every column of a table and turn the numbers into ledger rows.

    coded_ok names the columns that may be marked as holding codes; keys, the columns whose
    distinct count is exact and whose uniqueness is recorded; dates, each date column's share of
    published values that parsed and the SQL that measured it; staged, each column's count of
    non-empty published values, which the typed column must still hold.
    """
    at = now()
    select = ["count(*) AS rows"]
    for i, (c, t) in enumerate(types.items()):
        select += [f"{e} AS c{i}_{n}" for n, e in column_exprs(c, t, key=c in keys)]
    row = spark.sql(f"SELECT {', '.join(select)} FROM {fq(table)}").collect()[0].asDict()
    rows = row["rows"]
    stats = {
        c: {n: row[f"c{i}_{n}"] for n, _ in column_exprs(c, t, key=c in keys)}
        for i, (c, t) in enumerate(types.items())
    }
    for c, n in staged.items():
        if stats[c]["non_null"] != n:
            raise ValueError(f"{table}.{c} holds {stats[c]['non_null']:,} values, staged {n:,}")
    candidates = [
        c
        for c, s in stats.items()
        if c in coded_ok and s["non_null"] and s["approx_distinct"] <= CODED_CANDIDATE_MAX_APPROX
    ]
    values = value_counts(table, candidates)
    coded = {
        c: v
        for c, v in values.items()
        if sum(1 for value, _ in v if value is not None) <= CODED_MAX_DISTINCT
    }

    ledger = []
    for c, t in types.items():
        s = stats[c]
        subject = f"{table}.{c}"
        null_share = 1 - s["non_null"] / rows if rows else 0.0
        facts: dict = {
            "rows": rows,
            "type": t,
            "approx_distinct": s["approx_distinct"],
            "non_null": s["non_null"],
            "null_share": round(null_share, 6),
        }
        source = column_source(table, c, t, key=c in keys)
        if not s["non_null"]:
            statement = f"{subject} is NULL in all {rows:,} rows."
        else:
            if c in coded:
                facts["distinct"] = sum(1 for value, _ in coded[c] if value is not None)
                spread = distinct_values(facts["distinct"])
            elif "distinct" in s:
                facts["distinct"] = s["distinct"]
                spread = distinct_values(s["distinct"])
            else:
                spread = "about " + distinct_values(s["approx_distinct"])
            statement = f"{subject} has {spread} across {rows:,} rows, NULL in {pct(null_share)}"
            if t in NUMBER_TYPES:
                facts["range"] = {"min": s["min"], "max": s["max"]}
                statement += f"; its values run from {s['min']} to {s['max']}"
            if c in dates:
                share, check_sql = dates[c]
                facts["date"] = {"format": DATE_FORMAT, "parse_share": round(share, 6)}
                facts["range"] = {"min": str(s["min"]), "max": str(s["max"])}
                statement += f"; {pct(share)} of its values are dates written {DATE_FORMAT}"
                source += ";\n" + check_sql
            if c in coded:
                facts["coded"] = True
                facts["values"] = [
                    {"value": value, "rows": n, "share": round(n / rows, 6)}
                    for value, n in coded[c]
                ]
                statement += "; it holds codes"
                source += ";\n" + values_source(table, c)
            statement += "."
        if c in keys:
            facts["unique"] = s["distinct"] == rows
            if s["non_null"]:
                statement = statement[:-1] + (
                    "; every row has its own value." if facts["unique"] else "; values repeat."
                )
        ledger.append(ledger_row(subject, statement, facts, source, at))
        for value, n in coded.get(c, []):
            if value is None:
                continue
            quoted = value.replace("'", "''")
            ledger.append(
                ledger_row(
                    f"{subject} = '{quoted}'",
                    f"{subject} is '{value}' in {n:,} of {rows:,} rows ({pct(n / rows)}).",
                    {"rows": n, "share": round(n / rows, 6), "table_rows": rows},
                    values_source(table, c),
                    at,
                )
            )
    report(
        f"  {table}: {rows:,} rows, {len(types)} columns, ledger rows {len(ledger)}; "
        f"coded {sorted(coded)}; all NULL "
        f"{[c for c, s in stats.items() if not s['non_null']]}"
    )
    return ledger


# COMMAND ----------

date_index = PUBLISHED_NAMES.index(DATE_COLUMN)
date_published = checks[f"c{date_index}_present"]
date_check_sql = (
    f"SELECT count(NULLIF(`{DATE_COLUMN}`, '')) AS published, "
    f"count(try_to_date(`{DATE_COLUMN}`, '{DATE_FORMAT}')) AS parsed FROM {fq(STAGE)}"
)
dates = {
    DATE_COLUMN: (
        checks[f"c{date_index}_parsed"] / date_published if date_published else 0.0,
        date_check_sql,
    )
}

report()
report("== profile")
ledger = profile(
    FLIGHTS,
    TYPES,
    coded_ok={c for c, t in TYPES.items() if t == "STRING"} | set(INT_CODES),
    keys=set(),
    dates=dates,
    staged={c: checks[f"c{i}_present"] for i, c in enumerate(PUBLISHED_NAMES)},
)
LOOKUP_TYPES = {"code": "STRING", "description": "STRING"}
for table in LOOKUP_TABLES:
    ledger += profile(table, LOOKUP_TYPES, coded_ok=set(), keys={"code"}, dates={}, staged={})

# COMMAND ----------

table_types = {FLIGHTS: TYPES, **{t: LOOKUP_TYPES for t in LOOKUP_TABLES}}
(OUT / "flights.json").write_text(
    json.dumps(
        {
            "catalog": CATALOG,
            "schema": SCHEMA,
            "types": table_types,
            "held_back": {},
        },
        indent=2,
    )
    + "\n"
)
with (OUT / "ledger.jsonl").open("w") as f:
    for row in ledger:
        f.write(json.dumps(row) + "\n")
spark.sql(f"DROP TABLE IF EXISTS {fq(STAGE)}")
report()
report(f"flights load finished {now()}")
dbutils.notebook.exit("\n".join(REPORT_LINES)[:900_000])
