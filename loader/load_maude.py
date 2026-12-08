# Databricks notebook source
# Loads the FDA MAUDE current-year files into Unity Catalog exactly as published (one table per
# file, every column STRING), writes the table list the statement check allows, and profiles every
# column of the six data tables into the measured ledger.
#
# Widgets: catalog, schema, volume (the zips sit in /Volumes/<catalog>/<schema>/<volume>/zips/);
# mode, either load_and_profile (extract the zips, reload the tables, then profile them) or
# profile_only (profile the tables an earlier load_and_profile run left in place, reading its line
# counts from out/parts/; the code dictionaries are not profiled, so this mode skips them); and
# tables (comma-separated table names to run; empty runs all of them).
# Outputs in the volume: files/<table>/ (the extracted data), out/maude.json (the table list),
# out/ledger.jsonl (the measured profile) and out/report.txt (the load checks, per table).

import base64
import json
import re
import subprocess
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from databricks.sdk.runtime import dbutils, spark

# COMMAND ----------

dbutils.widgets.text("catalog", "")
dbutils.widgets.text("schema", "")
dbutils.widgets.text("volume", "")
dbutils.widgets.text("mode", "")
dbutils.widgets.text("tables", "")

MODES = ("load_and_profile", "profile_only")
MODE = dbutils.widgets.get("mode")
if MODE not in MODES:
    raise ValueError(f"widget mode must be one of {MODES}, got {MODE!r}")
PROFILE_ONLY = MODE == "profile_only"

IDENTIFIER = re.compile(r"^[A-Za-z0-9_]+$")
# Column names stay as published, which includes hyphens (device's UDI-DI); SQL quotes them.
COLUMN_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")
CATALOG, SCHEMA, VOLUME = (dbutils.widgets.get(n) for n in ("catalog", "schema", "volume"))
for widget_name, widget_value in (("catalog", CATALOG), ("schema", SCHEMA), ("volume", VOLUME)):
    if not IDENTIFIER.match(widget_value):
        raise ValueError(f"widget {widget_name} must be a plain identifier, got {widget_value!r}")

ROOT = Path(f"/Volumes/{CATALOG}/{SCHEMA}/{VOLUME}")
ZIPS, FILES, OUT = ROOT / "zips", ROOT / "files", ROOT / "out"
PARTS = OUT / "parts"
PARTS.mkdir(parents=True, exist_ok=True)

# table -> (zip file, fixed header for a file published without one)
DATA_TABLES = {
    "mdrfoi": ("mdrfoi.zip", None),
    "device": ("device.zip", None),
    "patient": ("patient.zip", None),
    "foitext": ("foitext.zip", None),
    "foidevproblem": ("foidevproblem.zip", ["MDR_REPORT_KEY", "DEVICE_PROBLEM_CODE"]),
    "patientproblemcode": ("patientproblemcode.zip", None),
}
# The code dictionaries are the held-back answer key: loaded, listed apart, never profiled.
DICTIONARIES = {
    "deviceproblemcodes": "deviceproblemcodes2025.zip",
    "patientproblemcodes": "patientproblemcodes2026.zip",
}
ALL_TABLES = {**{t: z for t, (z, _) in DATA_TABLES.items()}, **DICTIONARIES}
MASTER = "mdrfoi"
REPORT_KEY = "MDR_REPORT_KEY"

requested = [t.strip() for t in dbutils.widgets.get("tables").split(",") if t.strip()]
unknown = sorted(set(requested) - set(ALL_TABLES))
if unknown:
    raise ValueError(f"unknown tables {unknown}; known: {sorted(ALL_TABLES)}")
if PROFILE_ONLY and set(requested) & set(DICTIONARIES):
    raise ValueError(f"profile_only skips the dictionaries {sorted(DICTIONARIES)}; drop them")
# Smallest zip first, so a fault in any stage shows on a small file before the narratives load.
TO_RUN = sorted(
    requested or (DATA_TABLES if PROFILE_ONLY else ALL_TABLES),
    key=lambda t: (ZIPS / ALL_TABLES[t]).stat().st_size,
)

# Longer values are never parsed, which keeps the narratives out of the date check.
DATE_MAX_LENGTH = 23
# A bare year counts as a date only when it is four digits inside this range.
YEAR_MIN, YEAR_MAX = 1900, 2100


def parse_as(q: str, fmt: str) -> str:
    """SQL that is the value as a timestamp when it is written in fmt, and NULL otherwise."""
    if fmt == "yyyy":
        return (
            f"CASE WHEN length({q}) = 4 AND {q} RLIKE '^[0-9]{{4}}$'"
            f" AND try_cast({q} AS INT) BETWEEN {YEAR_MIN} AND {YEAR_MAX}"
            f" THEN try_to_timestamp({q}, 'yyyy') END"
        )
    return f"CASE WHEN length({q}) <= {DATE_MAX_LENGTH} THEN try_to_timestamp({q}, '{fmt}') END"


DATE_FORMATS = [
    "MM/dd/yyyy",
    "yyyy/MM/dd",
    "yyyy/MM/dd HH:mm:ss",
    "yyyy/MM/dd HH:mm:ss.SSS",  # mdrfoi.DATE_FACILITY_AWARE
    "yyyyMMdd",
    "yyyy",  # device.DATE_REMOVED_YEAR, device.IMPLANT_DATE_YEAR
]
DATE_MIN_SHARE = 0.99
CODED_MAX_DISTINCT = 50
# approx_count_distinct can read a little off; candidates up to this get an exact value count.
CODED_CANDIDATE_MAX_APPROX = 75
CHUNK = 16 * 1024 * 1024

REPORT = OUT / "report.txt"
REPORT_LINES: list[str] = []


def report(line: str = "") -> None:
    """Print a line and rewrite the report file (volume files take no appends)."""
    print(line)
    REPORT_LINES.append(line)
    REPORT.write_text("\n".join(REPORT_LINES) + "\n")


def save_section(table: str, start: int) -> None:
    """Keep a table's report lines, so a partial reload still reports every table."""
    (PARTS / f"{table}.report.txt").write_text("\n".join(REPORT_LINES[start:]) + "\n")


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


report(f"MAUDE {MODE} started {now()}; tables this run: {', '.join(TO_RUN)}")

# COMMAND ----------

# Inspect every zip before extracting anything: one data member each, and a method zipfile reads.
for table in [] if PROFILE_ONLY else TO_RUN:
    with zipfile.ZipFile(ZIPS / ALL_TABLES[table]) as zf:
        members = [m for m in zf.infolist() if not m.is_dir()]
        listing = [(m.filename, m.file_size, m.compress_size, m.compress_type) for m in members]
        report(f"zip {ALL_TABLES[table]}: {listing}")
        if len(members) != 1:
            raise ValueError(f"{ALL_TABLES[table]} holds {len(members)} files, expected 1")

# COMMAND ----------


def copy_counting(src, out) -> dict:
    """Copy a stream, counting its line terminators and NUL bytes on the way."""
    size = lf = cr = crlf = nul = 0
    prev_cr = False
    last = b""
    while chunk := src.read(CHUNK):
        out.write(chunk)
        size += len(chunk)
        lf += chunk.count(b"\n")
        cr += chunk.count(b"\r")
        nul += chunk.count(b"\x00")
        crlf += chunk.count(b"\r\n") + (1 if prev_cr and chunk.startswith(b"\n") else 0)
        prev_cr = chunk.endswith(b"\r")
        last = chunk[-1:]
    unterminated = 1 if size and last not in (b"\n", b"\r") else 0
    return {
        "bytes": size,
        "lines": lf + unterminated,
        "crlf": crlf,
        "bare_lf": lf - crlf,
        "bare_cr": cr - crlf,
        "nul_bytes": nul,
        "unterminated_last_line": bool(unterminated),
    }


def extract(table: str) -> tuple[Path, dict]:
    """Stream the zip's one member into files/<table>/ and record its line counts."""
    zip_path = ZIPS / ALL_TABLES[table]
    dest_dir = FILES / table
    dest_dir.mkdir(parents=True, exist_ok=True)
    counts_path = PARTS / f"{table}.lines.json"
    with zipfile.ZipFile(zip_path) as zf:
        member = next(m for m in zf.infolist() if not m.is_dir())
        dest = dest_dir / Path(member.filename).name
        if dest.exists() and dest.stat().st_size == member.file_size and counts_path.exists():
            counts = json.loads(counts_path.read_text())
            if counts["file"] == dest.name:
                return dest, counts
        for old in dest_dir.iterdir():
            old.unlink()
        with dest.open("wb") as out:
            if member.compress_type == 9:  # Deflate64, which zipfile cannot read
                proc = subprocess.Popen(
                    ["unzip", "-p", str(zip_path), member.filename], stdout=subprocess.PIPE
                )
                counts = copy_counting(proc.stdout, out)
                if proc.wait() != 0:
                    raise RuntimeError(f"unzip failed on {zip_path}")
            else:
                with zf.open(member) as src:
                    counts = copy_counting(src, out)
    if counts["bytes"] != member.file_size:
        raise RuntimeError(f"{dest} has {counts['bytes']} bytes, zip says {member.file_size}")
    counts["file"] = dest.name
    counts_path.write_text(json.dumps(counts))
    return dest, counts


def extracted_file(table: str) -> tuple[Path, dict]:
    """The file and line counts an earlier extract left, for a run that does not reload."""
    counts_path = PARTS / f"{table}.lines.json"
    if not counts_path.exists():
        raise RuntimeError(f"{counts_path} is missing: run mode load_and_profile for {table}")
    counts = json.loads(counts_path.read_text())
    path = FILES / table / counts["file"]
    if not path.exists() or path.stat().st_size != counts["bytes"]:
        raise RuntimeError(f"{path} is not the extracted file: run mode load_and_profile")
    return path, counts


def header_of(path: Path, *, dictionary: bool) -> tuple[list[str], int]:
    """Column names from the file's first line, and that line's length in bytes."""
    with path.open("rb") as f:
        first = f.readline()
    text = first.decode("utf-8-sig" if dictionary else "iso-8859-1").rstrip("\r\n")
    columns = text.split("," if dictionary else "|")
    if any(not COLUMN_NAME.match(c) for c in columns) or len(set(columns)) != len(columns):
        raise ValueError(f"{path.name} header is not a list of distinct names: {columns}")
    return columns, len(first.rstrip(b"\r\n"))


def load(table: str, columns: list[str], *, header: bool, dictionary: bool) -> None:
    schema_ddl = ", ".join(f"`{c}` STRING" for c in columns)
    options = [
        "format => 'csv'",
        f"schema => {sql_str(schema_ddl)}",
        f"header => {'true' if header else 'false'}",
        "schemaEvolutionMode => 'none'",
    ]
    if dictionary:
        options.append("encoding => 'UTF-8'")
    else:
        # Records end in CRLF; a bare LF inside a value (mdrfoi, device) stays in the value.
        options += [
            "sep => '|'",
            "encoding => 'ISO-8859-1'",
            "quote => ''",
            "lineSep => '\\r\\n'",
        ]
    spark.sql(
        f"CREATE OR REPLACE TABLE {fq(table)} AS SELECT * FROM read_files("
        f"'{FILES / table}', {', '.join(options)})"
    )


def describe(table: str) -> list[tuple[str, str]]:
    columns = []
    for r in spark.sql(f"DESCRIBE TABLE {fq(table)}").collect():
        if not r.col_name or r.col_name.startswith("#"):
            break
        columns.append((r.col_name, r.data_type))
    return columns


# COMMAND ----------


def column_exprs(c: str) -> list[tuple[str, str]]:
    """(name, expression) pairs measured for one column; shared by the pass and the ledger."""
    q = f"`{c}`"
    exprs = [
        ("non_null", f"count({q})"),
        ("approx_distinct", f"approx_count_distinct({q})"),
        ("chars", f"sum(length({q}))"),
    ]
    for i, fmt in enumerate(DATE_FORMATS):
        exprs.append((f"parse_{i}", f"count({parse_as(q, fmt)})"))
    if "DATE" in c.upper():
        any_parse = ", ".join(parse_as(q, fmt) for fmt in DATE_FORMATS)
        unparsed = f"CASE WHEN {q} IS NOT NULL AND coalesce({any_parse}) IS NULL THEN {q} END"
        exprs += [("unparsed_min", f"min({unparsed})"), ("unparsed_max", f"max({unparsed})")]
    if c.upper().endswith("_KEY"):
        exprs += [
            ("distinct", f"count(DISTINCT {q})"),
            ("non_numeric", f"count_if({q} IS NOT NULL AND try_cast({q} AS BIGINT) IS NULL)"),
        ]
    return exprs


def column_source(table: str, c: str) -> str:
    select = ", ".join(f"{e} AS {n}" for n, e in [("rows", "count(*)"), *column_exprs(c)])
    return f"SELECT {select} FROM {fq(table)}"


def values_source(table: str, c: str) -> str:
    return f"SELECT `{c}` AS value, count(*) AS rows FROM {fq(table)} GROUP BY `{c}`"


def measure(table: str, columns: list[str]) -> tuple[int, dict[str, dict]]:
    """The one aggregate pass over a table: every column's counts in a single scan."""
    select = ["count(*) AS rows"]
    for i, c in enumerate(columns):
        select += [f"{e} AS c{i}_{n}" for n, e in column_exprs(c)]
    row = spark.sql(f"SELECT {', '.join(select)} FROM {fq(table)}").collect()[0].asDict()
    stats = {c: {n: row[f"c{i}_{n}"] for n, _ in column_exprs(c)} for i, c in enumerate(columns)}
    return row["rows"], stats


def value_counts(table: str, columns: list[str]) -> dict[str, list[tuple[str | None, int]]]:
    """Exact value counts for the coded candidates, in one narrow pass over just those columns."""
    if not columns:
        return {}
    pairs = ", ".join(f"'{c}', `{c}`" for c in columns)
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


def locate_breaks(table: str, ncols: int) -> None:
    """Group the raw lines by pipe count, to find lines a stray pipe or line break split."""
    rows = spark.sql(
        "SELECT pipes, count(*) AS n, min(head) AS first, max(head) AS last FROM ("
        "SELECT size(split(value, '[|]', -1)) - 1 AS pipes,"
        # The text reader keeps the raw ISO-8859-1 bytes, which are not valid UTF-8 strings;
        # the sample crosses to Python as base64 and is decoded there.
        " base64(CAST(left(value, 60) AS BINARY)) AS head"
        f" FROM read_files('{FILES / table}', format => 'text')) GROUP BY pipes ORDER BY n DESC"
    ).collect()
    for r in rows:
        flag = "" if r.pipes == ncols - 1 else "  <- not the header's pipe count"
        report(f"    lines with {r.pipes} pipes: {r.n:,}{flag}")
        if r.pipes != ncols - 1:
            first, last = (base64.b64decode(h).decode("iso-8859-1") for h in (r.first, r.last))
            report(f"      e.g. {first!r} .. {last!r}")


def ledger_row(subject: str, statement: str, facts: dict, source: str, at: str) -> dict:
    return {
        "subject": subject,
        "kind": "measured",
        "statement": statement,
        "facts": facts,
        "source": source,
        "measured_at": at,
    }


def profile(table: str, columns: list[str]) -> tuple[list[dict], int, dict[str, dict]]:
    """Measure every column and turn the numbers into ledger rows."""
    at = now()
    rows, stats = measure(table, columns)
    dates: dict[str, tuple[str, float]] = {}
    for c, s in stats.items():
        if s["non_null"]:
            parses = [s[f"parse_{i}"] for i in range(len(DATE_FORMATS))]
            best = max(range(len(parses)), key=parses.__getitem__)
            share = parses[best] / s["non_null"]
            if share >= DATE_MIN_SHARE:
                dates[c] = (DATE_FORMATS[best], share)
    candidates = [
        c
        for c, s in stats.items()
        if s["non_null"] and c not in dates and s["approx_distinct"] <= CODED_CANDIDATE_MAX_APPROX
    ]
    values = value_counts(table, candidates)
    coded = {
        c: v
        for c, v in values.items()
        if sum(1 for value, _ in v if value is not None) <= CODED_MAX_DISTINCT
    }

    ledger = []
    for c in columns:
        s = stats[c]
        subject = f"{table}.{c}"
        null_share = 1 - s["non_null"] / rows if rows else 0.0
        facts: dict = {
            "rows": rows,
            "approx_distinct": s["approx_distinct"],
            "null_share": round(null_share, 6),
        }
        source = column_source(table, c)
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
            if c in dates:
                fmt, share = dates[c]
                facts["date"] = {"format": fmt, "parse_share": round(share, 6)}
                statement += f"; {pct(share)} of its values are dates written {fmt}"
            if c in coded:
                facts["coded"] = True
                facts["values"] = [
                    {"value": value, "rows": n, "share": round(n / rows, 6)}
                    for value, n in coded[c]
                ]
                statement += "; it holds codes"
                source += ";\n" + values_source(table, c)
            statement += "."
        if "distinct" in s:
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
    marks = {"dates": dates, "coded": sorted(coded)}
    return ledger, rows, {"stats": stats, "marks": marks}


# COMMAND ----------

for table in TO_RUN:
    section_start = len(REPORT_LINES)
    started = time.monotonic()
    dictionary = table in DICTIONARIES
    fixed_header = None if dictionary else DATA_TABLES[table][1]
    path, counts = extracted_file(table) if PROFILE_ONLY else extract(table)
    extracted = time.monotonic()
    if fixed_header:
        columns, header_bytes = fixed_header, 0
    else:
        columns, header_bytes = header_of(path, dictionary=dictionary)
    if not PROFILE_ONLY:
        load(table, columns, header=fixed_header is None, dictionary=dictionary)
    loaded = time.monotonic()
    described = describe(table)
    (PARTS / f"{table}.columns.json").write_text(json.dumps(columns))

    report()
    report(f"== {table} ({path.name}, {counts['bytes']:,} bytes, {len(columns)} columns)")
    report(
        f"  line terminators: {counts['crlf']:,} CRLF, {counts['bare_lf']:,} bare LF, "
        f"{counts['bare_cr']:,} bare CR; NUL bytes {counts['nul_bytes']:,}; "
        f"last line unterminated: {counts['unterminated_last_line']}"
    )
    types = sorted({t for _, t in described})
    report(
        f"  DESCRIBE: {len(described)} columns, types {types}, "
        f"_rescued_data present: {'_rescued_data' in dict(described)}, "
        f"names match the header: {[n for n, _ in described] == columns}"
    )
    expected_rows = counts["lines"] - (0 if fixed_header else 1)

    if dictionary:
        rows = spark.sql(f"SELECT count(*) AS n FROM {fq(table)}").collect()[0].n
        report(f"  rows {rows:,} vs file lines minus header {expected_rows:,}")
        report(f"  first column: {described[0][0]}")
        report(f"  timings: extract {extracted - started:.0f}s, load {loaded - extracted:.0f}s")
        save_section(table, section_start)
        continue

    ledger, rows, measured = profile(table, columns)
    profiled = time.monotonic()
    stats, marks = measured["stats"], measured["marks"]
    crlf_records = counts["crlf"] - (0 if fixed_header else 1)
    report(
        f"  rows {rows:,} vs file lines minus header {expected_rows:,} "
        f"(difference {rows - expected_rows:+,}); vs CRLF-ended lines minus header "
        f"{crlf_records:,} (difference {rows - crlf_records:+,})"
    )
    chars = sum(s["chars"] or 0 for s in stats.values())
    # Bare LF and CR bytes sit inside values, so length() already counts them.
    rebuilt = chars + (len(columns) - 1) * rows + 2 * counts["crlf"] + header_bytes
    report(
        f"  bytes rebuilt from the table {rebuilt:,} vs file {counts['bytes']:,} "
        f"(difference {counts['bytes'] - rebuilt:+,})"
    )
    for c, s in stats.items():
        if "distinct" in s:
            report(
                f"  key {c}: NULL {rows - s['non_null']:,}, non-numeric {s['non_numeric']:,}, "
                f"distinct {s['distinct']:,}, unique {s['distinct'] == rows}"
            )
    last = columns[-1]
    report(f"  rows whose last column ({last}) is NULL: {rows - stats[last]['non_null']:,}")
    if rows != crlf_records or rebuilt != counts["bytes"]:
        locate_breaks(table, len(columns))
    for c, (fmt, share) in marks["dates"].items():
        report(f"  date {c}: {fmt} {share:.4%}")
    for c, s in stats.items():
        if "DATE" in c.upper() and c not in marks["dates"]:
            shares = {
                fmt: round(s[f"parse_{i}"] / s["non_null"], 4) if s["non_null"] else None
                for i, fmt in enumerate(DATE_FORMATS)
            }
            report(
                f"  DATE column without a date mark {c}: non-NULL {s['non_null']:,}, "
                f"shares {shares}, unparsed {s['unparsed_min']!r} .. {s['unparsed_max']!r}"
            )
    report(f"  coded: {marks['coded']}")
    report(f"  all NULL: {[c for c, s in stats.items() if not s['non_null']]}")
    with (PARTS / f"{table}.ledger.jsonl").open("w") as f:
        for row in ledger:
            f.write(json.dumps(row) + "\n")
    year_parses = f"parse_{DATE_FORMATS.index('yyyy')}"
    for c, s in stats.items():
        if s[year_parses] and c not in marks["dates"]:
            report(
                f"  year-shaped values without a date mark {c}: "
                f"{s[year_parses] / s['non_null']:.4%} of non-NULL"
            )
    stages = (
        ""
        if PROFILE_ONLY
        else (f"extract {extracted - started:.0f}s, load {loaded - extracted:.0f}s, ")
    )
    report(f"  timings: {stages}profile {profiled - loaded:.0f}s; ledger rows {len(ledger)}")
    save_section(table, section_start)

# COMMAND ----------

# Key coverage: the share of each child table's report keys found in the master records.
at = now()
coverage = []
report()
report("== key coverage")
for child in DATA_TABLES:
    if child == MASTER:
        continue
    source = (
        "SELECT count(*) AS rows, count(m.k) AS rows_matched, "
        f"count(DISTINCT c.{REPORT_KEY}) AS keys, "
        f"count(DISTINCT CASE WHEN m.k IS NOT NULL THEN c.{REPORT_KEY} END) AS keys_matched "
        f"FROM {fq(child)} c LEFT JOIN (SELECT DISTINCT {REPORT_KEY} AS k FROM {fq(MASTER)}) m "
        f"ON c.{REPORT_KEY} = m.k"
    )
    r = spark.sql(source).collect()[0]
    key_share = r.keys_matched / r.keys if r.keys else 0.0
    row_share = r.rows_matched / r.rows if r.rows else 0.0
    subject = f"{child}.{REPORT_KEY} -> {MASTER}.{REPORT_KEY}"
    coverage.append(
        ledger_row(
            subject,
            f"{pct(key_share)} of the distinct {child}.{REPORT_KEY} values ({r.keys_matched:,} "
            f"of {r.keys:,}) appear in {MASTER}.{REPORT_KEY}, covering {pct(row_share)} of "
            f"{child} rows.",
            {
                "keys": r.keys,
                "keys_matched": r.keys_matched,
                "key_share": round(key_share, 6),
                "rows": r.rows,
                "rows_matched": r.rows_matched,
                "row_share": round(row_share, 6),
            },
            source,
            at,
        )
    )
    report(
        f"  {subject}: keys {r.keys_matched:,}/{r.keys:,} ({key_share:.4%}), "
        f"rows {r.rows_matched:,}/{r.rows:,} ({row_share:.4%})"
    )

# COMMAND ----------

# Assemble the outputs from every table's parts, so a partial reload keeps the others' results.
tables = {t: json.loads((PARTS / f"{t}.columns.json").read_text()) for t in DATA_TABLES}
held_back = {t: json.loads((PARTS / f"{t}.columns.json").read_text()) for t in DICTIONARIES}
(OUT / "maude.json").write_text(
    json.dumps(
        {
            "catalog": CATALOG,
            "schema": SCHEMA,
            # Every MAUDE column is loaded as STRING.
            "types": {t: dict.fromkeys(columns, "STRING") for t, columns in tables.items()},
            "held_back": held_back,
        },
        indent=2,
    )
    + "\n"
)
with (OUT / "ledger.jsonl").open("w") as f:
    for t in DATA_TABLES:
        f.write((PARTS / f"{t}.ledger.jsonl").read_text())
    for row in coverage:
        f.write(json.dumps(row) + "\n")
report()
report(f"MAUDE {MODE} finished {now()}")
full_report = "".join((PARTS / f"{t}.report.txt").read_text() for t in ALL_TABLES)
coverage_start = REPORT_LINES.index("== key coverage") - 1
full_report += "\n".join(REPORT_LINES[coverage_start:]) + "\n"
REPORT.write_text(full_report)

dbutils.notebook.exit(full_report[:900_000])
