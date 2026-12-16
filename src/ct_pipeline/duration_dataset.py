"""
Extract a one-row-per-study ML dataset of Phase 3 clinical trials for predicting
trial duration in days (``duration_days``).

Features include study status (``overall_status``), primary ICD-10-CM chapter
(``icd10_chapter`` and ``num_icd10_chapters``), location/country counts, ratios, and region flags,
lead sponsor (name and class), number of subjects (enrollment), study type and design attributes,
primary outcome time frames, and study dates/date types.
Uses only DuckDB and the Python standard library.
"""

import csv
import json
import random
import re
from datetime import date
from pathlib import Path

import duckdb

from .llm_run import PHASE_ALIASES
from .queries import _ICD10_CHAPTERS

TABLES = (
    "studies",
    "study_condition_codes",
    "study_interventions",
    "study_locations",
    "study_outcomes",
    "study_text",
)
DEFAULT_PHASES = ("PHASE3",)
PREFIX = "analysis/phase3_duration/"
UNIT_DAYS = {
    "minute": 1.0 / 1440.0,
    "min": 1.0 / 1440.0,
    "hour": 1.0 / 24.0,
    "hr": 1.0 / 24.0,
    "day": 1.0,
    "week": 7.0,
    "wk": 7.0,
    "month": 30.44,
    "mo": 30.44,
    "year": 365.25,
    "yr": 365.25,
}
_WORD_NUMS = {
    "one": 1.0,
    "two": 2.0,
    "three": 3.0,
    "four": 4.0,
    "five": 5.0,
    "six": 6.0,
    "seven": 7.0,
    "eight": 8.0,
    "nine": 9.0,
    "ten": 10.0,
    "eleven": 11.0,
    "twelve": 12.0,
    "thirteen": 13.0,
    "fourteen": 14.0,
    "fifteen": 15.0,
    "sixteen": 16.0,
    "seventeen": 17.0,
    "eighteen": 18.0,
    "nineteen": 19.0,
    "twenty": 20.0,
    "twenty-four": 24.0,
    "thirty": 30.0,
    "thirty-six": 36.0,
    "forty-eight": 48.0,
    "sixty": 60.0,
    "seventy-two": 72.0,
}
_WORD_NUM = "(?:" + "|".join(sorted(_WORD_NUMS, key=len, reverse=True)) + ")"
_NUM = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
_UNIT_FULL = r"(?:minute|hour|day|week|month|year)s?"
_UNIT_ANY = r"(?:minute|min|hour|hr|day|week|wk|month|mo|year|yr)s?"
_NUM_UNIT_SEP = r"(?:(?:st|nd|rd|th)(?:\s+|-)|\s*|-)"
_WORD_UNIT_SEP = r"(?:\s+|-)"
_NUM_UNIT_LOOKAHEAD = rf"(?!\+?{_NUM}{_NUM_UNIT_SEP}{_UNIT_ANY}\b)"
_LIST_SEP = r"(?:\s*,\s*(?:(?:and|&)\s+)?|\s+(?:and|&|to)\s+|\s*[-–/]\s*)"
_FRAME_RE = re.compile(
    rf"(?:(?<!\d,)(?<![a-z\d.])(?P<num>{_NUM}){_NUM_UNIT_SEP}(?P<unit>{_UNIT_ANY})\b"
    rf"|\b(?P<wnum>{_WORD_NUM}){_WORD_UNIT_SEP}(?P<wunit>{_UNIT_FULL})\b"
    rf"|\b(?P<u_lead>{_UNIT_FULL})\s*(?P<nums>{_NUM_UNIT_LOOKAHEAD}\+?{_NUM}"
    rf"(?:{_LIST_SEP}{_NUM_UNIT_LOOKAHEAD}\+?{_NUM})*)(?!\d|\.\d))"
)
_PLAIN_NUM_RE = re.compile(_NUM)
_COMPOUND_SEP_RE = re.compile(r"^\s+(?:and\s+)?$")
_CYCLE_UNIT = r"(?:day|week|month)s?"
_CYCLE_NUM = rf"(?:{_NUM}|{_WORD_NUM})"
_CYCLE_UNIT_TAIL = rf"(?!{_NUM}{_NUM_UNIT_SEP}{_UNIT_ANY}\b(?!\s*\+?\d))"
_CYCLE_QUAL = rf"(?:(?:\s+|-){_CYCLE_NUM}(?:\s+|-){_CYCLE_UNIT}(?:\s+(?:treatment|chemotherapy|dosing))?)"
_CYCLE_LEN_RE = re.compile(
    rf"(?:\b(?:(?:each|every|per|one|1|a)\s+cycle|cycle\s+length)\s*(?:is|of|lasts?|=|:)?\s*"
    rf"(?<!\d,)(?<![a-z\d.])(?P<n1>{_CYCLE_NUM})(?:\s+|-)(?P<u1>{_CYCLE_UNIT})\b"
    rf"|(?<!\d,)(?<![a-z\d.])(?P<n2>{_CYCLE_NUM})(?:\s+|-)(?P<u2>{_CYCLE_UNIT})"
    rf"(?:\s+(?:(?:treatment|chemotherapy|dosing)\s+)?cycles?"
    rf"|\s*(?:per|for\s+each)\s+cycle|\s*/\s*cycle|\s+each\b(?!\s+{_UNIT_ANY}\b))\b)"
)
_CYCLE_COUNT_RE = re.compile(
    rf"(?:\bcycles?\s*(?P<c_nums>{_CYCLE_UNIT_TAIL}\d+(?!\d|\.\d)"
    rf"(?:{_LIST_SEP}{_CYCLE_UNIT_TAIL}\d+(?!\d|\.\d))*)"
    rf"|\b(?P<c_num>\d+|{_WORD_NUM}){_CYCLE_QUAL}?(?:\s+|-)cycles?\b)"
)
_SUSPICIOUS_TEXT_RE = re.compile(r"\b(?:age|ages|cycle|cycles)\b")
_CRITERIA_HEADER_RE = re.compile(
    r"^(?:key\s+)?(?:inclusion|exclusion)(?:\s+criteria)?\s*:?\s*$",
    re.IGNORECASE,
)
_CRITERIA_BULLET_RE = re.compile(r"^(?:[\*\-\+\u2022\u2013\u2014]\s+|\d{1,3}[.)]\s+|[a-zA-Z][.)]\s+)")
_BIOMARKER_RE = re.compile(
    r"\b(?:biomarker|biomarkers|mutation|mutations|mutated|genomic|genotype|genetic\s+test|"
    r"biopsy|biopsies|histologically\s+confirmed|cytologically\s+confirmed|pathologically\s+confirmed|"
    r"central\s+lab(?:oratory)?|pd-?l1|her2|egfr|brca[12]?|alk|kras|braf|msi-?h|dmmr|"
    r"molecular\s+(?:test|testing|profiling)|immunohistochemistry|ihc|fish|ngs)\b",
    re.IGNORECASE,
)
AUDIT_COLUMNS = [
    "bucket",
    "nct_id",
    "duration_days",
    "primary_outcome_max_days",
    "num_primary_outcomes",
    "primary_time_frames",
    "url",
]
CHAPTER_TITLES = {i: title for i, title in enumerate(_ICD10_CHAPTERS, start=1)}

REGION_COUNTRIES: dict[str, tuple[str, ...]] = {
    "has_us": ("United States", "United States of America", "Puerto Rico"),
    "has_canada": ("Canada",),
    "has_eu_uk": (
        "Austria",
        "Belgium",
        "Bulgaria",
        "Croatia",
        "Cyprus",
        "Czechia",
        "Czech Republic",
        "Denmark",
        "Estonia",
        "Finland",
        "France",
        "Germany",
        "Greece",
        "Hungary",
        "Iceland",
        "Ireland",
        "Italy",
        "Latvia",
        "Liechtenstein",
        "Lithuania",
        "Luxembourg",
        "Malta",
        "Netherlands",
        "Norway",
        "Poland",
        "Portugal",
        "Romania",
        "Slovakia",
        "Slovenia",
        "Spain",
        "Sweden",
        "Switzerland",
        "United Kingdom",
    ),
    "has_china": ("China", "Hong Kong", "Macau"),
    "has_japan": ("Japan",),
    "has_latam": (
        "Argentina",
        "Bolivia",
        "Brazil",
        "Chile",
        "Colombia",
        "Costa Rica",
        "Cuba",
        "Dominican Republic",
        "Ecuador",
        "El Salvador",
        "Guatemala",
        "Honduras",
        "Mexico",
        "Nicaragua",
        "Panama",
        "Paraguay",
        "Peru",
        "Uruguay",
        "Venezuela",
    ),
    "has_apac_other": (
        "Australia",
        "New Zealand",
        "South Korea",
        "Korea, Republic of",
        "Taiwan",
        "India",
        "Singapore",
        "Thailand",
        "Malaysia",
        "Philippines",
        "Vietnam",
        "Indonesia",
        "Pakistan",
        "Bangladesh",
        "Sri Lanka",
    ),
}
REGION_COLUMNS = (*REGION_COUNTRIES.keys(), "has_other_region")


def _sql_in_list(values: tuple[str, ...]) -> str:
    return "(" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + ")"


_ALL_NAMED_COUNTRIES_SQL = _sql_in_list(tuple(c for cs in REGION_COUNTRIES.values() for c in cs))
_US_COUNTRIES_SQL = _sql_in_list(REGION_COUNTRIES["has_us"])
_REGION_AGG_SQL = ",\n        ".join(
    [
        *(
            f"max(CASE WHEN country IN {_sql_in_list(cs)} THEN 1 ELSE 0 END) AS {col}"
            for col, cs in REGION_COUNTRIES.items()
        ),
        (
            f"max(CASE WHEN country IS NOT NULL AND country NOT IN {_ALL_NAMED_COUNTRIES_SQL} "
            "THEN 1 ELSE 0 END) AS has_other_region"
        ),
    ]
)
_REGION_PIVOT_SQL = ",\n    ".join(f"coalesce(loc.{col}, 0)::INTEGER AS {col}" for col in REGION_COLUMNS)

COLUMNS = [
    "nct_id",
    "overall_status",
    "duration_days",
    "icd10_chapter",
    "num_icd10_chapters",
    "num_locations",
    "num_countries",
    "has_no_locations",
    "is_multicountry",
    "subjects_per_location",
    "locations_per_country",
    "us_location_share",
    "top_country_share",
    *REGION_COLUMNS,
    "sponsor_name",
    "sponsor_class",
    "num_subjects",
    "enrollment_type",
    "study_type",
    "phase_group",
    "primary_purpose",
    "allocation",
    "intervention_model",
    "masking",
    "num_primary_outcomes",
    "primary_outcome_max_days",
    "num_secondary_outcomes",
    "has_secondary_outcomes",
    "secondary_outcome_max_days",
    "secondary_excess_days",
    "all_outcome_max_days",
    "total_outcomes",
    "total_criteria",
    "num_interventions",
    "has_dmc",
    "requires_biomarker_or_biopsy",
    "protocol_complexity_index",
    "start_date",
    "start_date_type",
    "completion_date_type",
    "start_year",
]


def _dataset_sql(coded_only: bool, actual_dates_only: bool, has_status_filter: bool) -> str:
    status_filter = "      AND list_contains(?::VARCHAR[], s.overall_status)\n" if has_status_filter else ""
    date_filter = (
        "      AND s.start_date_type IS DISTINCT FROM 'ESTIMATED'\n"
        "      AND s.completion_date_type IS DISTINCT FROM 'ESTIMATED'\n"
        "      AND s.start_end IS NOT NULL\n"
        "      AND s.start_end > 0\n"
        if actual_dates_only
        else ""
    )
    coded_filter = "WHERE pc.icd10_chapter IS NOT NULL\n" if coded_only else ""
    return f"""
WITH filtered_studies AS (
    SELECT
        s.nct_id,
        s.overall_status,
        CASE WHEN s.start_end > 0 THEN s.start_end::INTEGER END AS duration_days,
        s.lead_sponsor_name AS sponsor_name,
        s.lead_sponsor_class AS sponsor_class,
        s.enrollment_count AS num_subjects,
        s.enrollment_type,
        s.study_type,
        s.phase_group,
        s.primary_purpose,
        s.allocation,
        s.intervention_model,
        s.masking,
        CASE WHEN s.has_dmc THEN 1 ELSE 0 END::INTEGER AS has_dmc,
        s.start_date,
        s.start_date_type,
        s.completion_date_type,
        year(s.start_date)::INTEGER AS start_year
    FROM studies s
    WHERE list_contains(?::VARCHAR[], s.phase_group)
{status_filter}{date_filter}),
loc_country AS (
    SELECT nct_id, country, count(*)::INTEGER AS country_locations
    FROM study_locations
    WHERE country IS NOT NULL
    GROUP BY nct_id, country
),
loc_top AS (
    SELECT nct_id, max(country_locations)::INTEGER AS top_country_locations
    FROM loc_country
    GROUP BY nct_id
),
loc AS (
    SELECT
        nct_id,
        count(*)::INTEGER AS num_locations,
        count(DISTINCT country)::INTEGER AS num_countries,
        sum(CASE WHEN country IN {_US_COUNTRIES_SQL} THEN 1 ELSE 0 END)::INTEGER AS us_locations,
        {_REGION_AGG_SQL}
    FROM study_locations
    GROUP BY nct_id
),
icd_rows AS (
    SELECT nct_id, code, icd10_chapter, match_type
    FROM study_condition_codes
    WHERE code_system = 'ICD10CM'
      AND icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
),
chapter_ranked AS (
    SELECT
        nct_id,
        icd10_chapter,
        row_number() OVER (
            PARTITION BY nct_id
            ORDER BY
                max(CASE WHEN match_type = 'exact' THEN 1 ELSE 0 END) DESC,
                count(DISTINCT code) DESC,
                icd10_chapter ASC
        ) AS rn
    FROM icd_rows
    GROUP BY nct_id, icd10_chapter
),
primary_chapter AS (
    SELECT nct_id, icd10_chapter::INTEGER AS icd10_chapter
    FROM chapter_ranked
    WHERE rn = 1
),
chapter_multi AS (
    SELECT
        nct_id,
        count(DISTINCT icd10_chapter)::INTEGER AS num_icd10_chapters
    FROM icd_rows
    GROUP BY nct_id
),
all_outcomes AS (
    SELECT nct_id, count(*)::INTEGER AS total_outcomes
    FROM study_outcomes
    GROUP BY nct_id
),
interventions AS (
    SELECT nct_id, count(*)::INTEGER AS num_interventions
    FROM study_interventions
    GROUP BY nct_id
),
base AS (
    SELECT
        s.nct_id,
        s.overall_status,
        s.duration_days,
        pc.icd10_chapter,
        coalesce(ch.num_icd10_chapters, 0)::INTEGER AS num_icd10_chapters,
        coalesce(loc.num_locations, 0)::INTEGER AS num_locations,
        coalesce(loc.num_countries, 0)::INTEGER AS num_countries,
        CASE WHEN coalesce(loc.num_locations, 0) = 0 THEN 1 ELSE 0 END::INTEGER AS has_no_locations,
        CASE WHEN coalesce(loc.num_countries, 0) > 1 THEN 1 ELSE 0 END::INTEGER AS is_multicountry,
        CASE
            WHEN loc.num_locations > 0 AND s.num_subjects IS NOT NULL
            THEN round(s.num_subjects::DOUBLE / loc.num_locations, 4)
        END AS subjects_per_location,
        CASE
            WHEN loc.num_countries > 0
            THEN round(loc.num_locations::DOUBLE / loc.num_countries, 4)
        END AS locations_per_country,
        CASE
            WHEN loc.num_locations > 0
            THEN round(loc.us_locations::DOUBLE / loc.num_locations, 4)
        END AS us_location_share,
        CASE
            WHEN loc.num_locations > 0 AND lt.top_country_locations IS NOT NULL
            THEN round(lt.top_country_locations::DOUBLE / loc.num_locations, 4)
        END AS top_country_share,
        {_REGION_PIVOT_SQL},
        s.sponsor_name,
        s.sponsor_class,
        s.num_subjects,
        s.enrollment_type,
        s.study_type,
        s.phase_group,
        s.primary_purpose,
        s.allocation,
        s.intervention_model,
        s.masking,
        coalesce(po.num_primary_outcomes, 0)::INTEGER AS num_primary_outcomes,
        po.primary_outcome_max_days,
        coalesce(po.num_secondary_outcomes, 0)::INTEGER AS num_secondary_outcomes,
        CASE WHEN coalesce(po.num_secondary_outcomes, 0) > 0 THEN 1 ELSE 0 END::INTEGER AS has_secondary_outcomes,
        po.secondary_outcome_max_days,
        CASE
            WHEN po.primary_outcome_max_days IS NOT NULL AND po.secondary_outcome_max_days IS NOT NULL
            THEN round(greatest(0.0, po.secondary_outcome_max_days - po.primary_outcome_max_days), 1)
            WHEN coalesce(po.num_secondary_outcomes, 0) = 0 AND po.primary_outcome_max_days IS NOT NULL
            THEN 0.0
        END AS secondary_excess_days,
        CASE
            WHEN po.primary_outcome_max_days IS NOT NULL AND po.secondary_outcome_max_days IS NOT NULL
            THEN greatest(po.primary_outcome_max_days, po.secondary_outcome_max_days)
            ELSE coalesce(po.primary_outcome_max_days, po.secondary_outcome_max_days)
        END AS all_outcome_max_days,
        coalesce(ao.total_outcomes, 0)::INTEGER AS total_outcomes,
        coalesce(el.total_criteria, 0)::INTEGER AS total_criteria,
        coalesce(iv.num_interventions, 0)::INTEGER AS num_interventions,
        s.has_dmc,
        coalesce(el.requires_biomarker_or_biopsy, 0)::INTEGER AS requires_biomarker_or_biopsy,
        s.start_date,
        s.start_date_type,
        s.completion_date_type,
        s.start_year
    FROM filtered_studies s
    LEFT JOIN loc USING (nct_id)
    LEFT JOIN loc_top lt USING (nct_id)
    LEFT JOIN primary_chapter pc USING (nct_id)
    LEFT JOIN chapter_multi ch USING (nct_id)
    LEFT JOIN all_outcomes ao USING (nct_id)
    LEFT JOIN interventions iv USING (nct_id)
    LEFT JOIN _phase3_outcomes po USING (nct_id)
    LEFT JOIN _phase3_eligibility el USING (nct_id)
    {coded_filter}
)
SELECT
    nct_id,
    overall_status,
    duration_days,
    icd10_chapter,
    num_icd10_chapters,
    num_locations,
    num_countries,
    has_no_locations,
    is_multicountry,
    subjects_per_location,
    locations_per_country,
    us_location_share,
    top_country_share,
    {", ".join(REGION_COLUMNS)},
    sponsor_name,
    sponsor_class,
    num_subjects,
    enrollment_type,
    study_type,
    phase_group,
    primary_purpose,
    allocation,
    intervention_model,
    masking,
    num_primary_outcomes,
    primary_outcome_max_days,
    num_secondary_outcomes,
    has_secondary_outcomes,
    secondary_outcome_max_days,
    secondary_excess_days,
    all_outcome_max_days,
    total_outcomes,
    total_criteria,
    num_interventions,
    has_dmc,
    requires_biomarker_or_biopsy,
    round(
        (
            percent_rank() OVER (ORDER BY total_outcomes)
            + percent_rank() OVER (ORDER BY total_criteria)
            + percent_rank() OVER (ORDER BY num_interventions)
            + percent_rank() OVER (ORDER BY num_countries)
            + percent_rank() OVER (ORDER BY has_dmc)
            + percent_rank() OVER (ORDER BY requires_biomarker_or_biopsy)
        ) / 6.0,
        4
    ) AS protocol_complexity_index,
    start_date,
    start_date_type,
    completion_date_type,
    start_year
FROM base
ORDER BY nct_id
"""


def _parse_num(raw: str) -> float:
    return _WORD_NUMS[raw] if raw in _WORD_NUMS else float(raw.replace(",", ""))


def _cycle_span_days(t: str) -> float | None:
    lengths: list[tuple[int, float]] = []
    for m in _CYCLE_LEN_RE.finditer(t):
        raw_n, raw_u = (m.group("n1"), m.group("u1")) if m.group("n1") is not None else (m.group("n2"), m.group("u2"))
        days = _parse_num(raw_n) * UNIT_DAYS[raw_u.rstrip("s")]
        if 0 < days <= 365.25:
            lengths.append(((m.start() + m.end()) // 2, days))
    if not lengths:
        return None
    best = None
    for m in _CYCLE_COUNT_RE.finditer(t):
        pos = (m.start() + m.end()) // 2
        cycle_len = min(lengths, key=lambda item: abs(item[0] - pos))[1]
        if m.group("c_nums") is not None:
            counts = [float(num) for num in _PLAIN_NUM_RE.findall(m.group("c_nums"))]
        else:
            counts = [_parse_num(m.group("c_num"))]
        for n in counts:
            total = n * cycle_len
            if total < 365.25 * 30:
                best = total if best is None else max(best, total)
    return best


def frame_days(text: str | None) -> float | None:
    """Longest time span (in days) named in an outcome time frame ('Baseline up to Week 24' -> 168.0)."""
    best = None
    t = (text or "").lower()
    prev_end = -1
    prev_unit_days = 0.0
    compound_days = 0.0
    for m in _FRAME_RE.finditer(t):
        if m.group("num") is not None or m.group("wnum") is not None:
            raw_num = m.group("num") if m.group("num") is not None else m.group("wnum")
            raw_unit = m.group("unit") if m.group("num") is not None else m.group("wunit")
            unit_days = UNIT_DAYS[raw_unit.rstrip("s")]
            d = _parse_num(raw_num) * unit_days
            if prev_end >= 0 and unit_days < prev_unit_days and _COMPOUND_SEP_RE.match(t[prev_end : m.start()]):
                compound_days += d
            else:
                compound_days = d
            prev_end = m.end()
            prev_unit_days = unit_days
            if compound_days < 365.25 * 30:
                best = compound_days if best is None else max(best, compound_days)
        else:
            prev_end = -1
            unit_days = UNIT_DAYS[m.group("u_lead").rstrip("s")]
            for num in _PLAIN_NUM_RE.findall(m.group("nums")):
                d = float(num.replace(",", "")) * unit_days
                if d < 365.25 * 30:
                    best = d if best is None else max(best, d)
    cycle_days = _cycle_span_days(t)
    if cycle_days is not None:
        best = cycle_days if best is None else max(best, cycle_days)
    return round(best, 1) if best is not None else None


def _populate_outcomes(
    con: duckdb.DuckDBPyConnection, phase_list: list[str], status_list: list[str] | None = None
) -> None:
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _phase3_outcomes ("
        "nct_id VARCHAR, num_primary_outcomes INTEGER, primary_outcome_max_days DOUBLE, "
        "num_secondary_outcomes INTEGER, secondary_outcome_max_days DOUBLE)"
    )
    status_clause = "AND list_contains(?::VARCHAR[], s.overall_status)" if status_list else ""
    params: list = [phase_list]
    if status_list:
        params.append(status_list)
    rows = con.execute(
        f"""
        SELECT o.nct_id, lower(o.outcome_type) AS otype, o.time_frame
        FROM study_outcomes o
        JOIN studies s USING (nct_id)
        WHERE lower(o.outcome_type) IN ('primary', 'secondary')
          AND list_contains(?::VARCHAR[], s.phase_group)
          {status_clause}
        """,
        params,
    ).fetchall()
    p_counts: dict[str, int] = {}
    p_longest: dict[str, float] = {}
    s_counts: dict[str, int] = {}
    s_longest: dict[str, float] = {}
    for nct_id, otype, tf in rows:
        d = frame_days(tf)
        if otype == "primary":
            p_counts[nct_id] = p_counts.get(nct_id, 0) + 1
            if d is not None:
                prev = p_longest.get(nct_id)
                if prev is None or d > prev:
                    p_longest[nct_id] = d
        else:
            s_counts[nct_id] = s_counts.get(nct_id, 0) + 1
            if d is not None:
                prev = s_longest.get(nct_id)
                if prev is None or d > prev:
                    s_longest[nct_id] = d
    nct_ids = set(p_counts) | set(s_counts)
    if nct_ids:
        con.executemany(
            "INSERT INTO _phase3_outcomes VALUES (?, ?, ?, ?, ?)",
            [
                (nct_id, p_counts.get(nct_id, 0), p_longest.get(nct_id), s_counts.get(nct_id, 0), s_longest.get(nct_id))
                for nct_id in nct_ids
            ],
        )


def parse_eligibility(text: str | None) -> tuple[int, int]:
    """Return ``(total_criteria, requires_biomarker_or_biopsy)`` from ClinicalTrials.gov eligibility text."""
    if not text or not text.strip():
        return 0, 0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    content = [ln for ln in lines if not _CRITERIA_HEADER_RE.match(ln)]
    bulleted = [ln for ln in content if _CRITERIA_BULLET_RE.match(ln)]
    total_criteria = len(bulleted) if bulleted else sum(1 for ln in content if len(ln) >= 2)
    biomarker = 1 if _BIOMARKER_RE.search(text) else 0
    return total_criteria, biomarker


def _populate_eligibility(
    con: duckdb.DuckDBPyConnection, phase_list: list[str], status_list: list[str] | None = None
) -> None:
    con.execute(
        "CREATE OR REPLACE TEMP TABLE _phase3_eligibility ("
        "nct_id VARCHAR, total_criteria INTEGER, requires_biomarker_or_biopsy INTEGER)"
    )
    status_clause = "AND list_contains(?::VARCHAR[], s.overall_status)" if status_list else ""
    params: list = [phase_list]
    if status_list:
        params.append(status_list)
    rows = con.execute(
        f"""
        SELECT t.nct_id, t.eligibility_criteria
        FROM study_text t
        JOIN studies s USING (nct_id)
        WHERE list_contains(?::VARCHAR[], s.phase_group)
          {status_clause}
        """,
        params,
    ).fetchall()
    parsed = [(nct_id, *parse_eligibility(elig)) for nct_id, elig in rows]
    if parsed:
        con.executemany("INSERT INTO _phase3_eligibility VALUES (?, ?, ?)", parsed)


def normalize_phases(phases) -> list[str]:
    """Normalize a phase string ('PHASE3,PHASE2/3') or iterable to uppercase phase_group values."""
    if isinstance(phases, str):
        phases = phases.split(",")
    cleaned = [PHASE_ALIASES.get(p, p) for p in (str(x).strip().upper() for x in (phases or [])) if p]
    return cleaned or list(DEFAULT_PHASES)


def normalize_statuses(statuses) -> list[str]:
    """Normalize a comma-separated status string or iterable to uppercase overall_status values (empty = all)."""
    if not statuses:
        return []
    if isinstance(statuses, str):
        statuses = statuses.split(",")
    return [p for p in (str(x).strip().upper() for x in statuses) if p]


def build_dataset_table(
    con: duckdb.DuckDBPyConnection,
    *,
    phases=DEFAULT_PHASES,
    statuses=None,
    coded_only: bool = False,
    actual_dates_only: bool = False,
    table_name: str = "phase3_duration_dataset",
) -> int:
    """Create a temp table ``table_name`` with the extracted dataset and return its row count."""
    phase_list = normalize_phases(phases)
    status_list = normalize_statuses(statuses)
    _populate_outcomes(con, phase_list, status_list or None)
    _populate_eligibility(con, phase_list, status_list or None)
    sql = _dataset_sql(
        coded_only=coded_only,
        actual_dates_only=actual_dates_only,
        has_status_filter=bool(status_list),
    )
    params: list = [phase_list]
    if status_list:
        params.append(status_list)
    con.execute(f"CREATE OR REPLACE TEMP TABLE {table_name} AS {sql}", params)
    return con.execute(f"SELECT count(*) FROM {table_name}").fetchone()[0]


def fetch_rows(
    con: duckdb.DuckDBPyConnection,
    *,
    phases=DEFAULT_PHASES,
    statuses=None,
    coded_only: bool = False,
    actual_dates_only: bool = False,
) -> list[dict]:
    """Return the extracted dataset as a list of dicts (one per study)."""
    build_dataset_table(
        con,
        phases=phases,
        statuses=statuses,
        coded_only=coded_only,
        actual_dates_only=actual_dates_only,
    )
    cur = con.execute("SELECT * FROM phase3_duration_dataset")
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def summarize_dataset(
    con: duckdb.DuckDBPyConnection,
    *,
    table_name: str = "phase3_duration_dataset",
    phases=DEFAULT_PHASES,
    statuses=None,
    coded_only: bool = False,
    actual_dates_only: bool = False,
    run_id: str | None = None,
) -> dict:
    """Compute summary statistics and missingness for the built temp table."""
    n = con.execute(f"SELECT count(*) FROM {table_name}").fetchone()[0]
    coded = con.execute(f"SELECT count(*) FROM {table_name} WHERE icd10_chapter IS NOT NULL").fetchone()[0]
    multi = con.execute(f"SELECT count(*) FROM {table_name} WHERE num_icd10_chapters > 1").fetchone()[0]
    with_duration = con.execute(f"SELECT count(*) FROM {table_name} WHERE duration_days IS NOT NULL").fetchone()[0]

    stats = con.execute(
        f"""
        SELECT
            min(duration_days),
            quantile_cont(duration_days, 0.25),
            quantile_cont(duration_days, 0.5),
            avg(duration_days),
            quantile_cont(duration_days, 0.75),
            quantile_cont(duration_days, 0.95),
            max(duration_days)
        FROM {table_name}
        WHERE duration_days IS NOT NULL
        """
    ).fetchone()
    duration_stats = (
        {
            "min": int(stats[0]),
            "p25": round(float(stats[1]), 1),
            "median": round(float(stats[2]), 1),
            "mean": round(float(stats[3]), 1),
            "p75": round(float(stats[4]), 1),
            "p95": round(float(stats[5]), 1),
            "max": int(stats[6]),
        }
        if with_duration
        else {}
    )

    missing_cols = [
        "duration_days",
        "icd10_chapter",
        "sponsor_name",
        "sponsor_class",
        "num_subjects",
        "study_type",
        "primary_purpose",
        "allocation",
        "intervention_model",
        "masking",
        "primary_outcome_max_days",
        "secondary_outcome_max_days",
        "secondary_excess_days",
        "all_outcome_max_days",
    ]
    missing_expr = ", ".join(f"count(*) FILTER (WHERE {c} IS NULL)" for c in missing_cols)
    missing_vals = con.execute(f"SELECT {missing_expr} FROM {table_name}").fetchone()
    missing = {c: int(v) for c, v in zip(missing_cols, missing_vals, strict=True)}
    zero_locations = con.execute(f"SELECT count(*) FROM {table_name} WHERE num_locations = 0").fetchone()[0]

    chapters = [
        {"chapter": int(ch), "title": CHAPTER_TITLES[int(ch)], "studies": int(cnt)}
        for ch, cnt in con.execute(
            f"""
            SELECT icd10_chapter, count(*)
            FROM {table_name}
            WHERE icd10_chapter IS NOT NULL
            GROUP BY 1
            ORDER BY 2 DESC, 1
            """
        ).fetchall()
    ]
    by_status = {
        (k or "NULL"): int(v)
        for k, v in con.execute(
            f"SELECT overall_status, count(*) FROM {table_name} GROUP BY 1 ORDER BY 2 DESC, 1"
        ).fetchall()
    }
    sponsor_classes = {
        (k or "NULL"): int(v)
        for k, v in con.execute(
            f"SELECT sponsor_class, count(*) FROM {table_name} GROUP BY 1 ORDER BY 2 DESC, 1"
        ).fetchall()
    }
    study_types = {
        (k or "NULL"): int(v)
        for k, v in con.execute(
            f"SELECT study_type, count(*) FROM {table_name} GROUP BY 1 ORDER BY 2 DESC, 1"
        ).fetchall()
    }

    region_expr = ", ".join(f"coalesce(sum({col}), 0)" for col in REGION_COLUMNS)
    region_vals = con.execute(f"SELECT {region_expr} FROM {table_name}").fetchone()
    by_region = {col: int(v) for col, v in zip(REGION_COLUMNS, region_vals, strict=True)}

    return {
        "run_id": run_id,
        "generated_at": date.today().isoformat(),
        "phases": normalize_phases(phases),
        "statuses": normalize_statuses(statuses) or "ALL",
        "coded_only": coded_only,
        "actual_dates_only": actual_dates_only,
        "rows": int(n),
        "rows_with_duration": int(with_duration),
        "coded_rows": int(coded),
        "uncoded_rows": int(n - coded),
        "multi_chapter_rows": int(multi),
        "zero_location_rows": int(zero_locations),
        "duration_days": duration_stats,
        "missing": missing,
        "by_overall_status": by_status,
        "by_region": by_region,
        "by_primary_icd10_chapter": chapters,
        "by_sponsor_class": sponsor_classes,
        "by_study_type": study_types,
    }


def _sql_str(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def write_dataset(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path,
    *,
    phases=DEFAULT_PHASES,
    statuses=None,
    coded_only: bool = False,
    actual_dates_only: bool = False,
    run_id: str | None = None,
) -> dict:
    """Build the dataset and write CSV, Parquet, and summary.json into ``out_dir``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    build_dataset_table(
        con,
        phases=phases,
        statuses=statuses,
        coded_only=coded_only,
        actual_dates_only=actual_dates_only,
    )
    csv_path = out_dir / "phase3_duration.csv"
    parquet_path = out_dir / "phase3_duration.parquet"
    con.execute(f"COPY phase3_duration_dataset TO {_sql_str(csv_path)} (HEADER, DELIMITER ',')")
    con.execute(f"COPY phase3_duration_dataset TO {_sql_str(parquet_path)} (FORMAT parquet, COMPRESSION zstd)")
    summary = summarize_dataset(
        con,
        phases=phases,
        statuses=statuses,
        coded_only=coded_only,
        actual_dates_only=actual_dates_only,
        run_id=run_id,
    )
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def write_outcome_audit(
    con: duckdb.DuckDBPyConnection,
    csv_path: Path,
    *,
    table_name: str = "phase3_duration_dataset",
    per_bucket: int = 30,
    seed: int = 1,
) -> dict[str, int]:
    """Write a stratified sample CSV (suspicious / unparsed / random) for hand-checking frame_days."""
    rows = con.execute(
        f"""
        WITH tf AS (
            SELECT
                nct_id,
                string_agg(coalesce(nullif(trim(time_frame), ''), '(empty)'), ' | ' ORDER BY time_frame) AS frames
            FROM study_outcomes
            WHERE lower(outcome_type) = 'primary'
              AND nct_id IN (SELECT nct_id FROM {table_name})
            GROUP BY nct_id
        )
        SELECT
            d.nct_id,
            d.duration_days,
            d.primary_outcome_max_days,
            d.num_primary_outcomes,
            coalesce(tf.frames, '') AS primary_time_frames
        FROM {table_name} d
        LEFT JOIN tf USING (nct_id)
        ORDER BY d.nct_id
        """
    ).fetchall()

    suspicious, unparsed, normal = [], [], []
    for nct_id, dur, max_days, num_po, frames in rows:
        rec = {
            "nct_id": nct_id,
            "duration_days": dur,
            "primary_outcome_max_days": "" if max_days is None else max_days,
            "num_primary_outcomes": num_po,
            "primary_time_frames": frames,
            "url": f"https://clinicaltrials.gov/study/{nct_id}",
        }
        if max_days is None:
            if num_po > 0:
                unparsed.append(rec)
        elif (dur is not None and max_days > dur) or max_days >= 3652.5 or _SUSPICIOUS_TEXT_RE.search(frames.lower()):
            suspicious.append(rec)
        else:
            normal.append(rec)

    rng = random.Random(seed)
    out_rows = []
    counts: dict[str, int] = {}
    for bucket, pool in (("suspicious", suspicious), ("unparsed", unparsed), ("random", normal)):
        picked = pool if len(pool) <= per_bucket else sorted(rng.sample(pool, per_bucket), key=lambda r: r["nct_id"])
        counts[bucket] = len(picked)
        out_rows.extend({"bucket": bucket, **r} for r in picked)

    csv_path = Path(csv_path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=AUDIT_COLUMNS)
        w.writeheader()
        w.writerows(out_rows)
    counts["total"] = len(out_rows)
    return counts
