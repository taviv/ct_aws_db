"""
Dashboard SQL (DuckDB dialect), shared by the build step (static overview JSON) and the
query Lambda (filtered duration views). Every query is scoped to the CTE ``s`` — the studies
matching the selected phase group — so one SQL text serves every phase.
"""

import csv
from pathlib import Path

PHASE_GROUP_LABELS = {
    "EARLY_PHASE1": "Early Phase 1",
    "PHASE1": "Phase 1",
    "PHASE1/PHASE2": "Phase 1/2",
    "PHASE2": "Phase 2",
    "PHASE2/PHASE3": "Phase 2/3",
    "PHASE3": "Phase 3",
    "PHASE4": "Phase 4",
    "NA": "Not applicable",
}

# Free-text condition names grouped by spelling variant: case, punctuation, word order, plurals and a few
# filler words are ignored, so "Covid19" = "COVID-19" and "Diabetes Mellitus, Type 2" = "Type 2 Diabetes".
_CONDITION_FILLER_WORDS = ("mellitus", "of", "the", "and")
_CONDITION_KEY = f"""array_to_string(list_sort(list_distinct(list_filter(
    list_transform(regexp_extract_all(lower(condition_name), '[a-z]+|[0-9]+'),
        t -> CASE WHEN t = 'melitus' THEN 'mellitus'
                  WHEN length(t) > 3 AND t[-1:] = 's' AND t[-2:] NOT IN ('ss', 'us', 'is') THEN t[:-2]
                  ELSE t END),
    t -> t NOT IN {_CONDITION_FILLER_WORDS}))), ' ')"""

# ICD-10-CM chapter titles (shortened), indexed by study_condition_codes.icd10_chapter (1-22).
_ICD10_CHAPTERS = [
    "Infectious and parasitic (A00-B99)",
    "Neoplasms (C00-D49)",
    "Blood and immune (D50-D89)",
    "Endocrine and metabolic (E00-E89)",
    "Mental and behavioural (F01-F99)",
    "Nervous system (G00-G99)",
    "Eye (H00-H59)",
    "Ear (H60-H95)",
    "Circulatory (I00-I99)",
    "Respiratory (J00-J99)",
    "Digestive (K00-K95)",
    "Skin (L00-L99)",
    "Musculoskeletal (M00-M99)",
    "Genitourinary (N00-N99)",
    "Pregnancy and childbirth (O00-O9A)",
    "Perinatal (P00-P96)",
    "Congenital (Q00-Q99)",
    "Symptoms and abnormal findings (R00-R99)",
    "Injury and poisoning (S00-T88)",
    "External causes (V00-Y99)",
    "Health status and services (Z00-Z99)",
    "Special purposes (U00-U85)",
]
_ICD10_CHAPTER_LIST = "[" + ", ".join(f"'{c}'" for c in _ICD10_CHAPTERS) + "]"

# Catch-all codes left out of the top-categories chart: secondary malignancy of unspecified site (Neoplasm Metastasis),
# ill-defined head/face/neck site (head and neck cancers), unspecified non-Hodgkin lymphoma (generic Lymphoma) and
# unspecified immune disorder (generic Immune System Diseases).
_ICD10_CATCH_ALL = ("C79.9", "C76.0", "C85.9", "D89.9")

# Healthy-population categories (healthy volunteers, vaccination): left out of the disease charts and counted in the
# healthy_population card instead.
_HEALTHY_POPULATION = ("Z00", "Z23")
_HEALTHY_POPULATION_LIST = ", ".join(f"'{c}'" for c in _HEALTHY_POPULATION)


def _healthy_pattern() -> str:
    """The curated healthy-volunteer rule (data/condition_text_rules.csv), so the chart and Z00.6 coding agree."""
    with open(Path(__file__).parent / "data" / "condition_text_rules.csv", newline="") as f:
        rows = csv.DictReader(line for line in f if not line.startswith("#"))
        return next(r["pattern"] for r in rows if r["note"].startswith("Healthy volunteers"))


_HEALTHY_LABEL = "Healthy volunteers"
_CONDITION_GROUP = f"""CASE WHEN regexp_full_match(trim(regexp_replace(lower(condition_name), '[^a-z0-9]+', ' ', 'g')),
    '{_healthy_pattern().replace("?", "{0,1}").replace("'", "''")}') THEN '~healthy' ELSE {_CONDITION_KEY} END"""


OVERVIEW_QUERIES = {
    "icd10_chapters": f"""
        SELECT {_ICD10_CHAPTER_LIST}[icd10_chapter] AS label, COUNT(DISTINCT nct_id) AS value
        FROM study_condition_codes SEMI JOIN s USING (nct_id)
        WHERE code_system = 'ICD10CM' AND icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
          AND (icd10_category IS NULL OR icd10_category NOT IN ({_HEALTHY_POPULATION_LIST}))
        GROUP BY icd10_chapter ORDER BY 2 DESC, 1
    """,
    "top_icd10_categories": f"""
        SELECT icd10_category || ' ' || CASE WHEN length(l) > 45 THEN l[:44] || '…' ELSE l END AS label, value
        FROM (
            SELECT icd10_category, arg_min(label, length(code)) AS l, COUNT(DISTINCT nct_id) AS value
            FROM study_condition_codes SEMI JOIN s USING (nct_id)
            WHERE code_system = 'ICD10CM' AND icd10_category IS NOT NULL
              AND code NOT IN ({", ".join(f"'{c}'" for c in _ICD10_CATCH_ALL)})
              AND icd10_category NOT IN ({_HEALTHY_POPULATION_LIST})
            GROUP BY icd10_category
        )
        ORDER BY 2 DESC, 1 LIMIT 15
    """,
    "healthy_population": f"""
        SELECT COUNT(DISTINCT nct_id) AS studies,
               COUNT(DISTINCT nct_id) FILTER (WHERE icd10_category = 'Z23') AS vaccine
        FROM study_condition_codes SEMI JOIN s USING (nct_id)
        WHERE code_system = 'ICD10CM' AND icd10_category IN ({_HEALTHY_POPULATION_LIST})
    """,
    # LLM coding tab. "Before" is the deterministic codes alone; LLM codes are only added for studies with no
    # exact deterministic code, which also get no MeSH-ancestor fallback.
    "llm_coverage": """
        SELECT (SELECT COUNT(*) FROM s) AS total_studies,
               COUNT(*) FILTER (WHERE exact_before) AS exact_before,
               COUNT(*) FILTER (WHERE exact_before OR exact_llm) AS exact_after,
               COUNT(*) FILTER (WHERE exact_llm AND coded_before) AS broad_to_exact,
               COUNT(*) FILTER (WHERE exact_llm AND NOT coded_before) AS uncoded_to_exact,
               COUNT(*) FILTER (WHERE any_llm AND NOT exact_llm) AS llm_broad_only
        FROM (
            SELECT nct_id,
                   bool_or(via <> 'llm' AND match_type = 'exact') AS exact_before,
                   bool_or(via NOT IN ('llm', 'mesh_ancestor')) AS coded_before,
                   bool_or(via = 'llm' AND match_type = 'exact') AS exact_llm,
                   bool_or(via = 'llm') AS any_llm
            FROM study_condition_codes SEMI JOIN s USING (nct_id)
            WHERE code_system = 'ICD10CM'
            GROUP BY nct_id
        )
    """,
    "llm_top_categories": """
        SELECT icd10_category || ' ' || CASE WHEN length(l) > 45 THEN l[:44] || '…' ELSE l END AS label, value
        FROM (
            SELECT icd10_category, arg_min(label, length(code)) AS l, COUNT(DISTINCT nct_id) AS value
            FROM study_condition_codes SEMI JOIN s USING (nct_id)
            WHERE code_system = 'ICD10CM' AND via = 'llm' AND match_type = 'exact' AND icd10_category IS NOT NULL
            GROUP BY icd10_category
        )
        ORDER BY 2 DESC, 1 LIMIT 15
    """,
    # At most one example per first LLM category, so the table isn't all one disease.
    "llm_examples": """
        SELECT l.nct_id,
               (SELECT string_agg(condition_name, '; ' ORDER BY condition_name)
                FROM study_conditions c WHERE c.nct_id = l.nct_id) AS conditions,
               (SELECT string_agg(DISTINCT b.code, ' ' ORDER BY b.code)
                FROM study_condition_codes b
                WHERE b.nct_id = l.nct_id AND b.code_system = 'ICD10CM' AND b.via <> 'llm') AS before_codes,
               array_to_string(l.codes, '; ') AS llm_codes,
               CASE WHEN length(l.evidence) > 300 THEN l.evidence[:299] || '…' ELSE l.evidence END AS evidence
        FROM (
            SELECT nct_id, list(DISTINCT code || ' ' || label ORDER BY code || ' ' || label) AS codes,
                   arg_min(evidence, code) AS evidence, min(code) AS first_code
            FROM study_condition_codes SEMI JOIN s USING (nct_id)
            WHERE code_system = 'ICD10CM' AND via = 'llm' AND match_type = 'exact'
            GROUP BY nct_id
            QUALIFY row_number() OVER (PARTITION BY first_code ORDER BY hash(nct_id)) = 1
        ) l
        ORDER BY hash(l.nct_id) LIMIT 10
    """,
    "summary_stats": """
        SELECT
            COUNT(*)                                                         AS total_studies,
            COUNT(*) FILTER (WHERE overall_status = 'COMPLETED')             AS completed,
            COUNT(*) FILTER (WHERE overall_status = 'RECRUITING')            AS recruiting,
            COUNT(*) FILTER (WHERE overall_status = 'ACTIVE_NOT_RECRUITING') AS active_not_recruiting,
            COUNT(*) FILTER (WHERE overall_status = 'NOT_YET_RECRUITING')    AS not_yet_recruiting,
            COUNT(*) FILTER (WHERE overall_status = 'TERMINATED')            AS terminated,
            COUNT(*) FILTER (WHERE is_fda_regulated_drug)                    AS fda_regulated_drug,
            COUNT(*) FILTER (WHERE has_results)                              AS has_results,
            COUNT(*) FILTER (WHERE healthy_volunteers)                       AS healthy_volunteers
        FROM s
    """,
    "status_breakdown": """
        SELECT overall_status AS label, COUNT(*) AS value FROM s GROUP BY 1 ORDER BY 2 DESC
    """,
    "studies_by_year": """
        SELECT year(start_date) AS year, COUNT(*) AS count FROM s
        WHERE start_date IS NOT NULL AND year(start_date) BETWEEN 1990 AND year(current_date) + 5
        GROUP BY 1 ORDER BY 1
    """,
    "sponsor_class": """
        SELECT COALESCE(lead_sponsor_class, 'UNKNOWN') AS label, COUNT(*) AS value FROM s GROUP BY 1 ORDER BY 2 DESC
    """,
    "top_conditions": f"""
        SELECT CASE WHEN k = '~healthy' THEN '{_HEALTHY_LABEL}'
                    ELSE arg_min(condition_name, (-n, condition_name)) END AS label,
               COUNT(DISTINCT nct_id) AS value
        FROM (
            SELECT nct_id, condition_name, k, COUNT(*) OVER (PARTITION BY k, condition_name) AS n
            FROM (
                SELECT nct_id, condition_name, {_CONDITION_GROUP} AS k
                FROM study_conditions SEMI JOIN s USING (nct_id)
            )
        )
        GROUP BY k ORDER BY 2 DESC, 1 LIMIT 15
    """,
    "top_countries": """
        SELECT country AS label, COUNT(DISTINCT nct_id) AS value
        FROM study_locations SEMI JOIN s USING (nct_id)
        WHERE country IS NOT NULL
        GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 15
    """,
    "fda_regulated": """
        SELECT CASE WHEN is_fda_regulated_drug THEN 'FDA Regulated' ELSE 'Not FDA Regulated' END AS label,
               COUNT(*) AS value
        FROM s WHERE is_fda_regulated_drug IS NOT NULL GROUP BY 1 ORDER BY 2 DESC
    """,
    "intervention_types": """
        SELECT COALESCE(intervention_type, 'UNKNOWN') AS label, COUNT(*) AS value
        FROM study_interventions SEMI JOIN s USING (nct_id)
        GROUP BY 1 ORDER BY 2 DESC
    """,
    "recent_studies": """
        SELECT nct_id, brief_title, overall_status, strftime(start_date, '%Y-%m-%d') AS start_date,
               lead_sponsor_name, lead_sponsor_class, enrollment_count
        FROM s WHERE start_date IS NOT NULL AND start_date <= current_date
        ORDER BY s.start_date DESC, nct_id LIMIT 25
    """,
    "enrollment_distribution": """
        SELECT CASE
                 WHEN enrollment_count < 10   THEN '< 10'
                 WHEN enrollment_count < 50   THEN '10-49'
                 WHEN enrollment_count < 100  THEN '50-99'
                 WHEN enrollment_count < 250  THEN '100-249'
                 WHEN enrollment_count < 500  THEN '250-499'
                 WHEN enrollment_count < 1000 THEN '500-999'
                 ELSE '1000+'
               END AS label,
               COUNT(*) AS value
        FROM s WHERE enrollment_count IS NOT NULL
        GROUP BY 1 ORDER BY MIN(enrollment_count)
    """,
    "phase_groups": """
        SELECT phase_group AS label, COUNT(*) AS value FROM s GROUP BY 1 ORDER BY 1
    """,
    "countries_completed": """
        SELECT DISTINCT l.country AS label
        FROM study_locations l SEMI JOIN (SELECT nct_id FROM s WHERE overall_status = 'COMPLETED') USING (nct_id)
        WHERE l.country IS NOT NULL ORDER BY 1
    """,
}

_DURATION_BASE = "s.overall_status = 'COMPLETED' AND s.start_end IS NOT NULL AND s.start_end >= 0"

DURATION_QUERIES = {
    "duration_summary": """
        SELECT COUNT(*)                     AS total_studies,
               ROUND(AVG(start_end))        AS avg_duration_days,
               quantile_cont(start_end, 0.5) AS median_duration_days,
               MIN(start_end)               AS min_duration_days,
               MAX(start_end)               AS max_duration_days
        FROM s WHERE {where}
    """,
    "duration_histogram": """
        SELECT CASE
                 WHEN start_end < 180  THEN '< 6 mo'
                 WHEN start_end < 365  THEN '6-12 mo'
                 WHEN start_end < 730  THEN '1-2 yr'
                 WHEN start_end < 1095 THEN '2-3 yr'
                 WHEN start_end < 1825 THEN '3-5 yr'
                 ELSE '5+ yr'
               END AS bucket,
               COUNT(*) AS count,
               MIN(start_end) AS sort_key
        FROM s WHERE {where}
        GROUP BY 1 ORDER BY 3
    """,
    "duration_by_year": """
        SELECT year(s.completion_date) AS year, COUNT(*) AS studies, ROUND(AVG(s.start_end)) AS avg_duration_days
        FROM s WHERE {where} AND s.completion_date IS NOT NULL
          AND year(s.completion_date) BETWEEN 1990 AND year(current_date) + 5
        GROUP BY 1 ORDER BY 1
    """,
    "duration_by_sponsor": """
        SELECT COALESCE(s.lead_sponsor_class, 'UNKNOWN') AS sponsor_class, COUNT(*) AS studies,
               ROUND(AVG(s.start_end)) AS avg_duration_days
        FROM s WHERE {where}
        GROUP BY 1 ORDER BY 3 DESC
    """,
    "duration_by_phase": """
        SELECT s.phase_group, COUNT(*) AS studies, ROUND(AVG(s.start_end)) AS avg_duration_days,
               quantile_cont(s.start_end, 0.5) AS median_duration_days
        FROM s WHERE {where}
        GROUP BY 1 ORDER BY 1
    """,
    "duration_studies": """
        SELECT s.nct_id, s.brief_title, s.phase_group,
               strftime(s.start_date, '%Y-%m-%d')      AS start_date,
               strftime(s.completion_date, '%Y-%m-%d') AS completion_date,
               s.start_end AS duration_days, s.lead_sponsor_name, s.lead_sponsor_class,
               s.enrollment_count, s.healthy_volunteers,
               (SELECT COUNT(DISTINCT l2.country) FROM study_locations l2 WHERE l2.nct_id = s.nct_id) AS num_countries
        FROM s WHERE {where}
        ORDER BY s.start_end DESC, s.nct_id LIMIT 100
    """,
}

_REGULATORY_CTE = """,
reg_base AS (
    SELECT
        a.nct_id,
        s.brief_title,
        s.acronym,
        s.phase_group,
        s.overall_status,
        s.start_date,
        s.completion_date,
        s.lead_sponsor_name,
        s.lead_sponsor_class,
        s.enrollment_count,
        a.status AS approval_status,
        COALESCE(a.us_record_id, '') AS us_record_id,
        COALESCE(a.eu_record_id, '') AS eu_record_id,
        COALESCE(a.ca_record_id, '') AS ca_record_id,
        COALESCE(a.evidence_quote, '') AS approval_quote,
        COALESCE(a.reason, '') AS approval_reason,
        COALESCE(a.flags, '') AS approval_flags,
        COALESCE(a.paper_pmid, '') AS paper_pmid,
        COALESCE(a.paper_status, 'Unverified') AS paper_status,
        COALESCE(a.met_primary_endpoint, 'none') AS met_primary_endpoint,
        COALESCE(a.shared_paper, FALSE) AS shared_paper,
        COALESCE(a.verified_by, 'deterministic') AS verified_by,
        COALESCE(a.model, '') AS model,
        COALESCE(a.prompt_version, '') AS prompt_version,
        COALESCE(a.verified_at, '') AS verified_at,
        COALESCE(eu.status, 'Unverified') AS eu_status,
        COALESCE(eu.source, '') AS eu_source,
        COALESCE(eu.record_id, '') AS eu_reg_id,
        COALESCE(eu.match_method, '') AS eu_method,
        COALESCE(ca.status, 'Unverified') AS ca_status,
        COALESCE(ca.source, '') AS ca_source,
        COALESCE(ca.record_id, '') AS ca_reg_id,
        COALESCE(ca.match_method, '') AS ca_method,
        COALESCE(d.drug_approved_us, FALSE) AS drug_approved_us,
        COALESCE(d.drug_approved_eu, FALSE) AS drug_approved_eu,
        COALESCE(d.drug_approved_ca, FALSE) AS drug_approved_ca,
        COALESCE(d.own_product_us, FALSE) AS own_product_us,
        COALESCE(d.own_product_eu, FALSE) AS own_product_eu,
        COALESCE(d.own_product_ca, FALSE) AS own_product_ca,
        COALESCE(d.drugs_summary, '') AS drugs_summary,
        COALESCE(d.modalities, '') AS modalities,
        COALESCE(d.drug_search, '') AS drug_search
    FROM study_approval_links a
    JOIN s USING (nct_id)
    LEFT JOIN study_registry_links eu ON eu.nct_id = a.nct_id AND eu.region = 'EU'
    LEFT JOIN study_registry_links ca ON ca.nct_id = a.nct_id AND ca.region = 'CA'
    LEFT JOIN (
        SELECT
            nct_id,
            bool_or(match_us IN ('own product', 'same drug', 'same drug, other form')) AS drug_approved_us,
            bool_or(match_eu IN ('own product', 'same drug', 'same drug, other form')) AS drug_approved_eu,
            bool_or(match_ca IN ('own product', 'same drug', 'same drug, other form')) AS drug_approved_ca,
            bool_or(match_us = 'own product') AS own_product_us,
            bool_or(match_eu = 'own product') AS own_product_eu,
            bool_or(match_ca = 'own product') AS own_product_ca,
            string_agg(
                DISTINCT NULLIF(trim(COALESCE(NULLIF(generic_name, ''), name_in_trial)), ''), '; '
                ORDER BY NULLIF(trim(COALESCE(NULLIF(generic_name, ''), name_in_trial)), '')
            ) AS drugs_summary,
            string_agg(
                DISTINCT NULLIF(trim(treatment_type), ''), '; '
                ORDER BY NULLIF(trim(treatment_type), '')
            ) AS modalities,
            string_agg(
                concat_ws(' ', name_in_trial, generic_name, company_codes,
                          brand_us, record_us, brand_eu, record_eu, brand_ca, record_ca),
                ' '
            ) AS drug_search
        FROM study_drug_products
        GROUP BY nct_id
    ) d ON d.nct_id = a.nct_id
),
r AS (SELECT * FROM reg_base WHERE {where})
"""

REGULATORY_QUERIES = {
    "regulatory_summary": """
        SELECT
            (SELECT COUNT(*) FROM s) AS total_phase3_snapshot,
            COUNT(*) AS linked_trials,
            COUNT(*) FILTER (WHERE verified_by = 'bedrock') AS bedrock_verified,
            COUNT(*) FILTER (WHERE verified_by <> 'bedrock') AS deterministic_only,
            COUNT(*) FILTER (WHERE eu_status = 'Verified') AS eu_verified,
            COUNT(*) FILTER (WHERE eu_status = 'Possible') AS eu_possible,
            COUNT(*) FILTER (WHERE eu_status IN ('Verified', 'Possible') AND eu_source = 'EU: CTIS') AS eu_ctis,
            COUNT(*) FILTER (
                WHERE eu_status IN ('Verified', 'Possible') AND eu_source = 'EU: EudraCT register'
            ) AS eu_eudract,
            COUNT(*) FILTER (WHERE ca_status = 'Verified') AS ca_verified,
            COUNT(*) FILTER (WHERE ca_status = 'Possible') AS ca_possible,
            COUNT(*) FILTER (WHERE approval_status = 'Verified') AS app_verified,
            COUNT(*) FILTER (WHERE approval_status = 'Possible') AS app_possible,
            COUNT(*) FILTER (WHERE approval_status = 'Unverified') AS app_unverified,
            COUNT(*) FILTER (WHERE approval_status IN ('Verified', 'Possible') AND us_record_id <> '') AS app_us,
            COUNT(*) FILTER (WHERE approval_status IN ('Verified', 'Possible') AND eu_record_id <> '') AS app_eu,
            COUNT(*) FILTER (WHERE approval_status IN ('Verified', 'Possible') AND ca_record_id <> '') AS app_ca,
            COUNT(*) FILTER (WHERE drug_approved_us OR drug_approved_eu OR drug_approved_ca) AS drug_any,
            COUNT(*) FILTER (WHERE drug_approved_us) AS drug_us,
            COUNT(*) FILTER (WHERE drug_approved_eu) AS drug_eu,
            COUNT(*) FILTER (WHERE drug_approved_ca) AS drug_ca,
            COUNT(*) FILTER (WHERE paper_pmid <> '' AND paper_status IN ('Verified', 'Possible')) AS paper_linked,
            COUNT(*) FILTER (
                WHERE paper_pmid <> '' AND paper_status IN ('Verified', 'Possible') AND met_primary_endpoint = 'yes'
            ) AS endpoint_yes,
            COUNT(*) FILTER (
                WHERE paper_pmid <> '' AND paper_status IN ('Verified', 'Possible') AND met_primary_endpoint = 'no'
            ) AS endpoint_no,
            COUNT(*) FILTER (
                WHERE paper_pmid <> '' AND paper_status IN ('Verified', 'Possible') AND met_primary_endpoint = 'unclear'
            ) AS endpoint_unclear
        FROM r
    """,
    "regulatory_by_agency": """
        SELECT 'EU Registry (CTIS / EudraCT)' AS label,
               COUNT(*) FILTER (WHERE eu_status = 'Verified') AS tier1,
               COUNT(*) FILTER (WHERE eu_status = 'Possible') AS tier2,
               COUNT(*) FILTER (WHERE eu_status NOT IN ('Verified', 'Possible')) AS tier3
        FROM r
        UNION ALL
        SELECT 'Health Canada Registry',
               COUNT(*) FILTER (WHERE ca_status = 'Verified'),
               COUNT(*) FILTER (WHERE ca_status = 'Possible'),
               COUNT(*) FILTER (WHERE ca_status NOT IN ('Verified', 'Possible'))
        FROM r
        UNION ALL
        SELECT 'Trial-Specific Approval (Any Agency)',
               COUNT(*) FILTER (WHERE approval_status = 'Verified'),
               COUNT(*) FILTER (WHERE approval_status = 'Possible'),
               COUNT(*) FILTER (WHERE approval_status NOT IN ('Verified', 'Possible'))
        FROM r
        UNION ALL
        SELECT 'Drug-Level: FDA (US)',
               COUNT(*) FILTER (WHERE own_product_us),
               COUNT(*) FILTER (WHERE drug_approved_us AND NOT own_product_us),
               COUNT(*) FILTER (WHERE NOT drug_approved_us)
        FROM r
        UNION ALL
        SELECT 'Drug-Level: EMA (EU)',
               COUNT(*) FILTER (WHERE own_product_eu),
               COUNT(*) FILTER (WHERE drug_approved_eu AND NOT own_product_eu),
               COUNT(*) FILTER (WHERE NOT drug_approved_eu)
        FROM r
        UNION ALL
        SELECT 'Drug-Level: Health Canada',
               COUNT(*) FILTER (WHERE own_product_ca),
               COUNT(*) FILTER (WHERE drug_approved_ca AND NOT own_product_ca),
               COUNT(*) FILTER (WHERE NOT drug_approved_ca)
        FROM r
    """,
    "regulatory_overlap": """
        SELECT scope, combo, COUNT(*) AS count
        FROM (
            SELECT 'trial_approval' AS scope,
                   CASE
                     WHEN us AND eu AND ca THEN 'US + EU + CA'
                     WHEN us AND eu THEN 'US + EU'
                     WHEN us AND ca THEN 'US + CA'
                     WHEN eu AND ca THEN 'EU + CA'
                     WHEN us THEN 'US only'
                     WHEN eu THEN 'EU only'
                     WHEN ca THEN 'CA only'
                     ELSE NULL
                   END AS combo
            FROM (
                SELECT (approval_status IN ('Verified', 'Possible') AND us_record_id <> '') AS us,
                       (approval_status IN ('Verified', 'Possible') AND eu_record_id <> '') AS eu,
                       (approval_status IN ('Verified', 'Possible') AND ca_record_id <> '') AS ca
                FROM r
            )
            UNION ALL
            SELECT 'drug_level' AS scope,
                   CASE
                     WHEN drug_approved_us AND drug_approved_eu AND drug_approved_ca THEN 'US + EU + CA'
                     WHEN drug_approved_us AND drug_approved_eu THEN 'US + EU'
                     WHEN drug_approved_us AND drug_approved_ca THEN 'US + CA'
                     WHEN drug_approved_eu AND drug_approved_ca THEN 'EU + CA'
                     WHEN drug_approved_us THEN 'US only'
                     WHEN drug_approved_eu THEN 'EU only'
                     WHEN drug_approved_ca THEN 'CA only'
                     ELSE NULL
                   END AS combo
            FROM r
        ) combos
        WHERE combo IS NOT NULL
        GROUP BY 1, 2
        ORDER BY 1, 3 DESC, 2
    """,
    "regulatory_flags": """
        SELECT trim(flag) AS flag, COUNT(*) AS count
        FROM r, UNNEST(string_split(r.approval_flags, ',')) AS t(flag)
        WHERE trim(flag) <> ''
        GROUP BY 1
        ORDER BY 2 DESC, 1
    """,
    "regulatory_by_year": """
        SELECT year(completion_date) AS year,
               COUNT(*) FILTER (WHERE approval_status = 'Verified') AS verified,
               COUNT(*) FILTER (WHERE approval_status = 'Possible') AS possible,
               COUNT(*) FILTER (WHERE approval_status = 'Unverified') AS unverified
        FROM r
        WHERE completion_date IS NOT NULL
          AND year(completion_date) BETWEEN 2010 AND year(current_date) + 5
        GROUP BY 1
        ORDER BY 1
    """,
    "regulatory_by_modality": """
        SELECT COALESCE(NULLIF(trim(d.treatment_type), ''), 'Unspecified') AS label,
               COUNT(DISTINCT r.nct_id) AS total,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.approval_status = 'Verified') AS app_verified,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.approval_status = 'Possible') AS app_possible,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.eu_status IN ('Verified', 'Possible')) AS eu_linked,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.ca_status IN ('Verified', 'Possible')) AS ca_linked
        FROM r
        JOIN study_drug_products d USING (nct_id)
        GROUP BY 1
        ORDER BY 2 DESC, 1
        LIMIT 12
    """,
    "regulatory_by_chapter": f"""
        SELECT c.icd10_chapter AS chapter_num,
               {_ICD10_CHAPTER_LIST}[c.icd10_chapter] AS label,
               COUNT(DISTINCT r.nct_id) AS total,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.approval_status = 'Verified') AS app_verified,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.approval_status = 'Possible') AS app_possible,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status = 'Verified' AND r.us_record_id <> ''
               ) AS fda_verified,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status = 'Verified' AND r.eu_record_id <> ''
               ) AS ema_verified,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status = 'Verified' AND r.ca_record_id <> ''
               ) AS ca_verified,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status IN ('Verified', 'Possible') AND r.us_record_id <> ''
               ) AS fda_ver_pos,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status IN ('Verified', 'Possible') AND r.eu_record_id <> ''
               ) AS ema_ver_pos,
               COUNT(DISTINCT r.nct_id) FILTER (
                   WHERE r.approval_status IN ('Verified', 'Possible') AND r.ca_record_id <> ''
               ) AS ca_ver_pos,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.drug_approved_us) AS fda_drug,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.drug_approved_eu) AS ema_drug,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.drug_approved_ca) AS ca_drug,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.eu_status IN ('Verified', 'Possible')) AS eu_linked,
               COUNT(DISTINCT r.nct_id) FILTER (WHERE r.ca_status IN ('Verified', 'Possible')) AS ca_linked
        FROM r
        JOIN study_condition_codes c USING (nct_id)
        WHERE c.code_system = 'ICD10CM' AND c.icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
          AND (c.icd10_category IS NULL OR c.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST}))
        GROUP BY c.icd10_chapter
        ORDER BY 3 DESC, 2
        LIMIT 15
    """,
    "regulatory_filter_options": f"""
        SELECT 'year' AS kind, CAST(year(completion_date) AS VARCHAR) AS value, COUNT(*) AS count
        FROM reg_base
        WHERE completion_date IS NOT NULL AND year(completion_date) BETWEEN 2010 AND year(current_date) + 5
        GROUP BY 2
        UNION ALL
        SELECT 'status', COALESCE(overall_status, 'UNKNOWN'), COUNT(*)
        FROM reg_base
        GROUP BY 2
        UNION ALL
        SELECT 'sponsor_class', COALESCE(lead_sponsor_class, 'UNKNOWN'), COUNT(*)
        FROM reg_base
        GROUP BY 2
        UNION ALL
        SELECT 'country', country, cnt FROM (
            SELECT l.country, COUNT(DISTINCT l.nct_id) AS cnt
            FROM study_locations l
            JOIN reg_base rb USING (nct_id)
            WHERE l.country IS NOT NULL AND l.country <> ''
            GROUP BY 1
            ORDER BY 2 DESC, 1
            LIMIT 60
        )
        UNION ALL
        SELECT 'icd10_chapter',
               CAST(c.icd10_chapter AS VARCHAR) || '|' || {_ICD10_CHAPTER_LIST}[c.icd10_chapter],
               COUNT(DISTINCT c.nct_id)
        FROM study_condition_codes c
        JOIN reg_base rb USING (nct_id)
        WHERE c.code_system = 'ICD10CM' AND c.icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
          AND (c.icd10_category IS NULL OR c.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST}))
        GROUP BY c.icd10_chapter
        ORDER BY 1, 2
    """,
    "regulatory_trials": """
        SELECT nct_id, brief_title, acronym, phase_group, overall_status,
               strftime(completion_date, '%Y-%m-%d') AS completion_date,
               lead_sponsor_name, lead_sponsor_class, enrollment_count,
               drugs_summary, modalities,
               eu_status, eu_source, eu_reg_id,
               ca_status, ca_reg_id,
               approval_status, us_record_id, eu_record_id, ca_record_id, approval_flags,
               paper_pmid, paper_status, met_primary_endpoint, shared_paper, verified_by,
               drug_approved_us, drug_approved_eu, drug_approved_ca
        FROM r
        ORDER BY
            CASE approval_status WHEN 'Verified' THEN 0 WHEN 'Possible' THEN 1 ELSE 2 END,
            CASE WHEN eu_status = 'Verified' OR ca_status = 'Verified' THEN 0
                 WHEN eu_status = 'Possible' OR ca_status = 'Possible' THEN 1
                 ELSE 2 END,
            completion_date DESC NULLS LAST,
            nct_id
        LIMIT {limit} OFFSET {offset}
    """,
    "regulatory_trial_evidence": """
        SELECT a.nct_id,
               COALESCE(eu.status, 'Unverified') AS eu_status,
               COALESCE(eu.source, '') AS eu_source,
               COALESCE(eu.record_id, '') AS eu_record_id,
               COALESCE(eu.match_method, '') AS eu_method,
               COALESCE(eu.evidence_quote, '') AS eu_quote,
               COALESCE(eu.reason, '') AS eu_reason,
               COALESCE(ca.status, 'Unverified') AS ca_status,
               COALESCE(ca.source, '') AS ca_source,
               COALESCE(ca.record_id, '') AS ca_record_id,
               COALESCE(ca.match_method, '') AS ca_method,
               COALESCE(ca.evidence_quote, '') AS ca_quote,
               COALESCE(ca.reason, '') AS ca_reason,
               a.status AS approval_status,
               COALESCE(a.us_record_id, '') AS us_record_id,
               COALESCE(a.eu_record_id, '') AS eu_app_record_id,
               COALESCE(a.ca_record_id, '') AS ca_app_record_id,
               COALESCE(a.evidence_quote, '') AS approval_quote,
               COALESCE(a.reason, '') AS approval_reason,
               COALESCE(a.flags, '') AS approval_flags,
               COALESCE(a.paper_pmid, '') AS paper_pmid,
               COALESCE(a.paper_status, 'Unverified') AS paper_status,
               COALESCE(a.met_primary_endpoint, 'none') AS met_primary_endpoint,
               COALESCE(a.shared_paper, FALSE) AS shared_paper,
               COALESCE(a.verified_by, 'deterministic') AS verified_by,
               COALESCE(a.model, '') AS model,
               COALESCE(a.prompt_version, '') AS prompt_version,
               COALESCE(a.verified_at, '') AS verified_at
        FROM study_approval_links a
        LEFT JOIN study_registry_links eu ON eu.nct_id = a.nct_id AND eu.region = 'EU'
        LEFT JOIN study_registry_links ca ON ca.nct_id = a.nct_id AND ca.region = 'CA'
        WHERE a.nct_id = ?
    """,
    "regulatory_trial_drugs": """
        SELECT name_in_trial, generic_name, company_codes, treatment_type, acts_on,
               match_us, brand_us, record_us, approved_us,
               match_eu, brand_eu, record_eu, approved_eu,
               match_ca, brand_ca, record_ca, approved_ca
        FROM study_drug_products
        WHERE nct_id = ?
        ORDER BY name_in_trial, generic_name
    """,
}

_APPROVAL_CATALOG_CTE = """
WITH ph3 AS (
    SELECT nct_id FROM studies WHERE phase_group IN ('PHASE3', 'PHASE2/PHASE3')
),
ts_links AS (
    SELECT region, record_id, nct_id, 'Verified' AS status
    FROM approval_trial_links
    UNION ALL
    SELECT 'US' AS region, us_record_id AS record_id, nct_id, status
    FROM study_approval_links JOIN ph3 USING (nct_id)
    WHERE COALESCE(us_record_id, '') <> ''
    UNION ALL
    SELECT 'EU', eu_record_id, nct_id, status
    FROM study_approval_links JOIN ph3 USING (nct_id)
    WHERE COALESCE(eu_record_id, '') <> ''
    UNION ALL
    SELECT 'CA', ca_record_id, nct_id, status
    FROM study_approval_links JOIN ph3 USING (nct_id)
    WHERE COALESCE(ca_record_id, '') <> ''
),
ts_agg AS (
    SELECT region, record_id,
           COUNT(DISTINCT nct_id) FILTER (WHERE status = 'Verified') AS verified_trials,
           COUNT(DISTINCT nct_id) FILTER (WHERE status = 'Possible') AS possible_trials
    FROM ts_links
    GROUP BY 1, 2
),
drug_links AS (
    SELECT 'US' AS region, trim(split_part(record_us, ' (', 1)) AS record_id, nct_id
    FROM study_drug_products JOIN ph3 USING (nct_id)
    WHERE COALESCE(record_us, '') <> ''
      AND match_us IN ('own product', 'same drug', 'same drug, other form')
    UNION ALL
    SELECT 'EU', trim(split_part(record_eu, ' (', 1)), nct_id
    FROM study_drug_products JOIN ph3 USING (nct_id)
    WHERE COALESCE(record_eu, '') <> ''
      AND match_eu IN ('own product', 'same drug', 'same drug, other form')
    UNION ALL
    SELECT 'CA', trim(split_part(record_ca, ' (', 1)), nct_id
    FROM study_drug_products JOIN ph3 USING (nct_id)
    WHERE COALESCE(record_ca, '') <> ''
      AND match_ca IN ('own product', 'same drug', 'same drug, other form')
),
drug_agg AS (
    SELECT region, record_id, COUNT(DISTINCT nct_id) AS drug_match_trials
    FROM drug_links
    GROUP BY 1, 2
),
app_trials AS (
    SELECT DISTINCT region, record_id, nct_id
    FROM ts_links
    WHERE status IN ('Verified', 'Possible')
    UNION
    SELECT DISTINCT d.region, d.record_id, d.nct_id
    FROM drug_links d
    WHERE NOT EXISTS (
        SELECT 1 FROM ts_links t
        WHERE t.region = d.region AND t.record_id = d.record_id
          AND t.status IN ('Verified', 'Possible')
    )
),
app_base AS (
    SELECT
        a.agency,
        a.region,
        a.record_id,
        COALESCE(a.application_type, '') AS application_type,
        COALESCE(a.submission_class, '') AS submission_class,
        COALESCE(a.is_novel, FALSE) AS is_novel,
        COALESCE(a.brand_name, '') AS brand_name,
        COALESCE(a.active_ingredients, '') AS active_ingredients,
        COALESCE(a.sponsor, '') AS sponsor,
        COALESCE(a.approval_date, '') AS approval_date,
        a.approval_year,
        COALESCE(a.marketing_status, '') AS marketing_status,
        COALESCE(a.url, '') AS url,
        COALESCE(t.verified_trials, 0) AS verified_trials,
        COALESCE(t.possible_trials, 0) AS possible_trials,
        COALESCE(d.drug_match_trials, 0) AS drug_match_trials,
        CASE
            WHEN COALESCE(t.verified_trials, 0) > 0 THEN 'Verified'
            WHEN COALESCE(t.possible_trials, 0) > 0 THEN 'Possible'
            WHEN COALESCE(d.drug_match_trials, 0) > 0 THEN 'Drug-Level Only'
            ELSE 'Unlinked'
        END AS link_tier
    FROM regulatory_approvals a
    LEFT JOIN ts_agg t ON t.region = a.region AND t.record_id = a.record_id
    LEFT JOIN drug_agg d ON d.region = a.region AND d.record_id = a.record_id
),
ap AS (SELECT * FROM app_base WHERE {where})
"""

APPROVAL_CATALOG_QUERIES = {
    "approvals_summary": """
        SELECT
            (SELECT COUNT(*) FROM regulatory_approvals) AS total_catalog,
            COUNT(*) AS total_approvals,
            COUNT(*) FILTER (WHERE link_tier = 'Verified') AS verified,
            COUNT(*) FILTER (WHERE link_tier = 'Possible') AS possible,
            COUNT(*) FILTER (WHERE link_tier = 'Drug-Level Only') AS drug_only,
            COUNT(*) FILTER (WHERE link_tier = 'Unlinked') AS unlinked,
            COUNT(*) FILTER (WHERE is_novel) AS novel_total,
            COUNT(*) FILTER (WHERE is_novel AND link_tier = 'Verified') AS novel_verified,
            COUNT(*) FILTER (WHERE is_novel AND link_tier <> 'Unlinked') AS novel_linked_any,
            COUNT(*) FILTER (WHERE agency = 'FDA') AS fda_total,
            COUNT(*) FILTER (WHERE agency = 'EMA') AS ema_total,
            COUNT(*) FILTER (WHERE agency = 'Health Canada') AS ca_total
        FROM ap
    """,
    "approvals_by_year": """
        SELECT approval_year AS year,
               COUNT(*) FILTER (WHERE link_tier = 'Verified') AS verified,
               COUNT(*) FILTER (WHERE link_tier = 'Possible') AS possible,
               COUNT(*) FILTER (WHERE link_tier = 'Drug-Level Only') AS drug_only,
               COUNT(*) FILTER (WHERE link_tier = 'Unlinked') AS unlinked
        FROM ap
        WHERE approval_year BETWEEN 1938 AND year(current_date) + 1
        GROUP BY 1
        ORDER BY 1
    """,
    "approvals_by_class": """
        SELECT
            CASE
                WHEN agency = 'FDA' AND application_type = 'NDA' AND is_novel THEN 'FDA: Type 1 Novel NDA'
                WHEN agency = 'FDA' AND application_type = 'BLA' AND is_novel THEN 'FDA: Type 1 Novel BLA'
                WHEN agency = 'FDA' AND application_type = 'BLA' THEN 'FDA: Other BLA'
                WHEN agency = 'FDA' THEN 'FDA: Other NDA (Type 2-10)'
                WHEN agency = 'EMA' AND is_novel THEN 'EMA: New Medicine (EPAR)'
                WHEN agency = 'EMA' THEN 'EMA: Biosimilar / Generic'
                ELSE 'Health Canada: NDS'
            END AS label,
            COUNT(*) FILTER (WHERE link_tier = 'Verified') AS verified,
            COUNT(*) FILTER (WHERE link_tier = 'Possible') AS possible,
            COUNT(*) FILTER (WHERE link_tier = 'Drug-Level Only') AS drug_only,
            COUNT(*) FILTER (WHERE link_tier = 'Unlinked') AS unlinked
        FROM ap
        GROUP BY 1
        ORDER BY (verified + possible + drug_only + unlinked) DESC, 1
    """,
    "approvals_by_chapter": f"""
        SELECT c.icd10_chapter AS chapter_num,
               {_ICD10_CHAPTER_LIST}[c.icd10_chapter] AS label,
               COUNT(DISTINCT ap.region || ':' || ap.record_id) AS total,
               COUNT(DISTINCT ap.record_id) FILTER (WHERE ap.agency = 'FDA') AS fda_total,
               COUNT(DISTINCT ap.record_id) FILTER (
                   WHERE ap.agency = 'FDA' AND ap.link_tier = 'Verified'
               ) AS fda_verified,
               COUNT(DISTINCT ap.record_id) FILTER (WHERE ap.agency = 'EMA') AS ema_total,
               COUNT(DISTINCT ap.record_id) FILTER (
                   WHERE ap.agency = 'EMA' AND ap.link_tier = 'Verified'
               ) AS ema_verified,
               COUNT(DISTINCT ap.record_id) FILTER (WHERE ap.agency = 'Health Canada') AS ca_total,
               COUNT(DISTINCT ap.record_id) FILTER (
                   WHERE ap.agency = 'Health Canada' AND ap.link_tier = 'Verified'
               ) AS ca_verified,
               COUNT(DISTINCT ap.region || ':' || ap.record_id) FILTER (WHERE ap.link_tier = 'Verified') AS verified,
               COUNT(DISTINCT ap.region || ':' || ap.record_id) FILTER (WHERE ap.link_tier = 'Possible') AS possible,
               COUNT(DISTINCT ap.region || ':' || ap.record_id) FILTER (
                   WHERE ap.link_tier = 'Drug-Level Only'
               ) AS drug_only
        FROM ap
        JOIN app_trials t ON t.region = ap.region AND t.record_id = ap.record_id
        JOIN study_condition_codes c ON c.nct_id = t.nct_id
        WHERE c.code_system = 'ICD10CM' AND c.icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
          AND (c.icd10_category IS NULL OR c.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST}))
        GROUP BY c.icd10_chapter
        ORDER BY 3 DESC, 2
        LIMIT 15
    """,
    "approvals_filter_options": f"""
        SELECT 'year' AS kind, CAST(approval_year AS VARCHAR) AS value, COUNT(*) AS count
        FROM regulatory_approvals
        WHERE approval_year BETWEEN 1938 AND year(current_date) + 1
        GROUP BY 2
        UNION ALL
        SELECT 'agency', agency, COUNT(*)
        FROM regulatory_approvals
        WHERE agency IS NOT NULL AND agency <> ''
        GROUP BY 2
        UNION ALL
        SELECT 'application_type', application_type, COUNT(*)
        FROM regulatory_approvals
        WHERE application_type IS NOT NULL AND application_type <> ''
        GROUP BY 2
        UNION ALL
        SELECT 'icd10_chapter',
               CAST(c.icd10_chapter AS VARCHAR) || '|' || {_ICD10_CHAPTER_LIST}[c.icd10_chapter],
               COUNT(DISTINCT a.region || ':' || a.record_id)
        FROM app_base a
        JOIN app_trials t ON t.region = a.region AND t.record_id = a.record_id
        JOIN study_condition_codes c ON c.nct_id = t.nct_id
        WHERE c.code_system = 'ICD10CM' AND c.icd10_chapter BETWEEN 1 AND {len(_ICD10_CHAPTERS)}
          AND (c.icd10_category IS NULL OR c.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST}))
        GROUP BY c.icd10_chapter
        ORDER BY 1, 2
    """,
    "approvals_list": """
        SELECT agency, region, record_id, application_type, submission_class, is_novel,
               brand_name, active_ingredients, sponsor, approval_date, approval_year,
               marketing_status, url,
               verified_trials, possible_trials, drug_match_trials, link_tier
        FROM ap
        ORDER BY
            approval_date DESC,
            CASE link_tier WHEN 'Verified' THEN 0 WHEN 'Possible' THEN 1
                           WHEN 'Drug-Level Only' THEN 2 ELSE 3 END,
            record_id
        LIMIT {limit} OFFSET {offset}
    """,
    "approval_supporting_trials": """
        WITH matched AS (
            SELECT l.nct_id,
                   'Label-Cited Verified' AS link_type,
                   0 AS rank_order,
                   '' AS match_tier,
                   COALESCE(l.evidence_quote, '') AS evidence_quote,
                   COALESCE(a.paper_pmid, '') AS paper_pmid,
                   COALESCE(a.met_primary_endpoint, 'none') AS met_primary_endpoint
            FROM approval_trial_links l
            LEFT JOIN study_approval_links a USING (nct_id)
            WHERE l.region = ? AND l.record_id = ?
            UNION ALL
            SELECT a.nct_id,
                   CASE a.status
                       WHEN 'Verified' THEN 'Trial-Specific Verified'
                       WHEN 'Possible' THEN 'Trial-Specific Possible'
                       ELSE 'Trial-Specific Unverified'
                   END AS link_type,
                   CASE a.status WHEN 'Verified' THEN 1 WHEN 'Possible' THEN 2 ELSE 4 END AS rank_order,
                   '' AS match_tier,
                   COALESCE(a.evidence_quote, '') AS evidence_quote,
                   COALESCE(a.paper_pmid, '') AS paper_pmid,
                   COALESCE(a.met_primary_endpoint, 'none') AS met_primary_endpoint
            FROM study_approval_links a
            WHERE a.status IN ('Verified', 'Possible')
              AND (
                  (? = 'US' AND a.us_record_id = ?)
                  OR (? = 'EU' AND a.eu_record_id = ?)
                  OR (? = 'CA' AND a.ca_record_id = ?)
              )
            UNION ALL
            SELECT d.nct_id,
                   'Drug-Level Match' AS link_type,
                   3 AS rank_order,
                   CASE ? WHEN 'US' THEN COALESCE(d.match_us, '')
                          WHEN 'EU' THEN COALESCE(d.match_eu, '')
                          ELSE COALESCE(d.match_ca, '') END AS match_tier,
                   '' AS evidence_quote,
                   '' AS paper_pmid,
                   'none' AS met_primary_endpoint
            FROM study_drug_products d
            WHERE (? = 'US' AND trim(split_part(d.record_us, ' (', 1)) = ?
                   AND d.match_us IN ('own product', 'same drug', 'same drug, other form'))
               OR (? = 'EU' AND trim(split_part(d.record_eu, ' (', 1)) = ?
                   AND d.match_eu IN ('own product', 'same drug', 'same drug, other form'))
               OR (? = 'CA' AND trim(split_part(d.record_ca, ' (', 1)) = ?
                   AND d.match_ca IN ('own product', 'same drug', 'same drug, other form'))
        ),
        dedup AS (
            SELECT * FROM matched
            QUALIFY row_number() OVER (PARTITION BY nct_id ORDER BY rank_order, length(evidence_quote) DESC) = 1
        )
        SELECT d.nct_id,
               COALESCE(s.brief_title, '(outside snapshot — cited in regulatory label)') AS brief_title,
               COALESCE(s.acronym, '') AS acronym,
               COALESCE(s.phase_group, '') AS phase_group,
               COALESCE(s.overall_status, '') AS overall_status,
               CASE WHEN s.completion_date IS NOT NULL
                    THEN strftime(s.completion_date, '%Y-%m-%d') ELSE '' END AS completion_date,
               COALESCE(s.lead_sponsor_name, '') AS lead_sponsor_name,
               d.link_type, d.match_tier, d.evidence_quote, d.paper_pmid, d.met_primary_endpoint
        FROM dedup d
        LEFT JOIN studies s USING (nct_id)
        WHERE d.rank_order = 0 OR s.phase_group IN ('PHASE3', 'PHASE2/PHASE3')
        ORDER BY d.rank_order, s.completion_date DESC NULLS LAST, d.nct_id
        LIMIT 100
    """,
}

SINGLE_ROW_QUERIES = {
    "summary_stats",
    "duration_summary",
    "llm_coverage",
    "healthy_population",
    "regulatory_summary",
    "regulatory_trial_evidence",
    "approvals_summary",
}
ALL_QUERIES = sorted(
    set(OVERVIEW_QUERIES) | set(DURATION_QUERIES) | set(REGULATORY_QUERIES) | set(APPROVAL_CATALOG_QUERIES)
)


def _phase_cte(phase):
    if phase:
        return "WITH s AS (SELECT * FROM studies WHERE phase_group = ?) ", [phase]
    return "WITH s AS (SELECT * FROM studies) ", []


def build_duration_where(filters: dict):
    clauses, args = [_DURATION_BASE], []
    if filters.get("year"):
        clauses.append("year(s.completion_date) = ?")
        args.append(int(filters["year"]))
    if filters.get("healthy_volunteers") is not None:
        clauses.append("s.healthy_volunteers = ?")
        args.append(bool(filters["healthy_volunteers"]))
    if filters.get("multicountry"):
        clauses.append("(SELECT COUNT(DISTINCT l2.country) FROM study_locations l2 WHERE l2.nct_id = s.nct_id) > 1")
    elif filters.get("country"):
        clauses.append("EXISTS (SELECT 1 FROM study_locations l2 WHERE l2.nct_id = s.nct_id AND l2.country = ?)")
        args.append(str(filters["country"]))
    return " AND ".join(clauses), args


def _regulatory_study_cte(filters: dict):
    clauses, args = [], []
    if filters.get("phase"):
        clauses.append("phase_group = ?")
        args.append(str(filters["phase"]))
    else:
        clauses.append("phase_group IN ('PHASE3', 'PHASE2/PHASE3')")
    if filters.get("year"):
        clauses.append("year(completion_date) = ?")
        args.append(int(filters["year"]))
    if filters.get("status"):
        clauses.append("overall_status = ?")
        args.append(str(filters["status"]))
    if filters.get("sponsor_class"):
        clauses.append("COALESCE(lead_sponsor_class, 'UNKNOWN') = ?")
        args.append(str(filters["sponsor_class"]))
    if filters.get("country"):
        clauses.append("EXISTS (SELECT 1 FROM study_locations l2 WHERE l2.nct_id = studies.nct_id AND l2.country = ?)")
        args.append(str(filters["country"]))
    if filters.get("icd10_chapter"):
        clauses.append(
            "EXISTS (SELECT 1 FROM study_condition_codes c2 WHERE c2.nct_id = studies.nct_id"
            " AND c2.code_system = 'ICD10CM' AND c2.icd10_chapter = ?"
            f" AND (c2.icd10_category IS NULL OR c2.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST})))"
        )
        args.append(int(filters["icd10_chapter"]))
    return f"WITH s AS (SELECT * FROM studies WHERE {' AND '.join(clauses)}) ", args


def build_regulatory_where(filters: dict):
    clauses, args = ["TRUE"], []
    if filters.get("approval_status"):
        clauses.append("approval_status = ?")
        args.append(str(filters["approval_status"]))
    if filters.get("verified_by"):
        clauses.append("verified_by = ?")
        args.append(str(filters["verified_by"]))
    regulator = (filters.get("regulator") or "").lower()
    if regulator == "us":
        clauses.append("((approval_status IN ('Verified', 'Possible') AND us_record_id <> '') OR drug_approved_us)")
    elif regulator == "eu":
        clauses.append(
            "(eu_status IN ('Verified', 'Possible')"
            " OR (approval_status IN ('Verified', 'Possible') AND eu_record_id <> '')"
            " OR drug_approved_eu)"
        )
    elif regulator == "ca":
        clauses.append(
            "(ca_status IN ('Verified', 'Possible')"
            " OR (approval_status IN ('Verified', 'Possible') AND ca_record_id <> '')"
            " OR drug_approved_ca)"
        )
    if filters.get("search"):
        clauses.append(
            "instr(lower(concat_ws(' ', nct_id, brief_title, acronym, lead_sponsor_name, "
            "eu_reg_id, ca_reg_id, us_record_id, eu_record_id, ca_record_id, drug_search)), lower(?)) > 0"
        )
        args.append(str(filters["search"]))
    return " AND ".join(clauses), args


def build_approval_catalog_where(filters: dict):
    clauses, args = ["TRUE"], []
    if filters.get("agency"):
        clauses.append("agency = ?")
        args.append(str(filters["agency"]))
    if filters.get("region"):
        clauses.append("region = ?")
        args.append(str(filters["region"]).upper())
    if filters.get("year"):
        clauses.append("approval_year = ?")
        args.append(int(filters["year"]))
    if filters.get("application_type"):
        clauses.append("application_type = ?")
        args.append(str(filters["application_type"]).upper())
    if filters.get("novel_only"):
        clauses.append("is_novel = TRUE")
    if filters.get("link_tier"):
        clauses.append("link_tier = ?")
        args.append(str(filters["link_tier"]))
    if filters.get("icd10_chapter"):
        clauses.append(
            "EXISTS (SELECT 1 FROM app_trials at2 JOIN study_condition_codes c2 ON c2.nct_id = at2.nct_id"
            " WHERE at2.region = app_base.region AND at2.record_id = app_base.record_id"
            " AND c2.code_system = 'ICD10CM' AND c2.icd10_chapter = ?"
            f" AND (c2.icd10_category IS NULL OR c2.icd10_category NOT IN ({_HEALTHY_POPULATION_LIST})))"
        )
        args.append(int(filters["icd10_chapter"]))
    if filters.get("search"):
        clauses.append(
            "instr(lower(concat_ws(' ', record_id, brand_name, active_ingredients, sponsor, submission_class)), "
            "lower(?)) > 0"
        )
        args.append(str(filters["search"]))
    return " AND ".join(clauses), args


def build_query(name: str, filters: dict = None):
    """Return (sql, params) for a named query, or raise KeyError."""
    filters = filters or {}
    if name in ("regulatory_trial_evidence", "regulatory_trial_drugs"):
        return REGULATORY_QUERIES[name], [str(filters.get("nct_id") or "")]
    if name == "approval_supporting_trials":
        region = str(filters.get("region") or "").upper()
        rid = str(filters.get("record_id") or "")
        return APPROVAL_CATALOG_QUERIES[name], [
            region,
            rid,
            region,
            rid,
            region,
            rid,
            region,
            rid,
            region,
            region,
            rid,
            region,
            rid,
            region,
            rid,
        ]
    if name == "approvals_filter_options":
        return _APPROVAL_CATALOG_CTE.format(where="TRUE") + APPROVAL_CATALOG_QUERIES[name], []
    if name in APPROVAL_CATALOG_QUERIES:
        where, where_args = build_approval_catalog_where(filters)
        cte = _APPROVAL_CATALOG_CTE.format(where=where)
        body = APPROVAL_CATALOG_QUERIES[name]
        if name == "approvals_list":
            limit = max(1, min(200, int(filters.get("limit") or 100)))
            offset = max(0, int(filters.get("offset") or 0))
            body = body.format(limit=limit, offset=offset)
        return cte + body, where_args
    cte, args = _phase_cte(filters.get("phase"))
    if name in OVERVIEW_QUERIES:
        return cte + OVERVIEW_QUERIES[name], args
    if name in DURATION_QUERIES:
        where, where_args = build_duration_where(filters)
        return cte + DURATION_QUERIES[name].format(where=where), args + where_args
    if name in REGULATORY_QUERIES:
        cte, args = _regulatory_study_cte(filters)
        where, where_args = build_regulatory_where(filters)
        reg_cte = _REGULATORY_CTE.format(where=where)
        body = REGULATORY_QUERIES[name]
        if name == "regulatory_trials":
            limit = max(1, min(200, int(filters.get("limit") or 100)))
            offset = max(0, int(filters.get("offset") or 0))
            body = body.format(limit=limit, offset=offset)
        return cte + reg_cte + body, args + where_args
    raise KeyError(name)


# Snapshots published before the first reference build have no study_condition_codes.
_EMPTY_CONDITION_CODES = """
    CREATE VIEW IF NOT EXISTS study_condition_codes AS
    SELECT NULL::VARCHAR AS nct_id, NULL::VARCHAR AS code_system, NULL::VARCHAR AS code, NULL::VARCHAR AS label,
           NULL::INTEGER AS icd10_chapter, NULL::VARCHAR AS icd10_category, NULL::VARCHAR AS via,
           NULL::VARCHAR AS match_type, NULL::VARCHAR AS evidence
    WHERE false
"""

# Snapshots published before the first registry-publish run have no regulatory linkage tables.
_EMPTY_REGISTRY_TABLES = (
    """
    CREATE VIEW IF NOT EXISTS study_registry_links AS
    SELECT NULL::VARCHAR AS nct_id, NULL::VARCHAR AS region, NULL::VARCHAR AS source,
           NULL::VARCHAR AS record_id, NULL::VARCHAR AS status, NULL::VARCHAR AS match_method,
           NULL::VARCHAR AS evidence_quote, NULL::VARCHAR AS reason, NULL::VARCHAR AS verified_by,
           NULL::VARCHAR AS model, NULL::VARCHAR AS prompt_version, NULL::VARCHAR AS verified_at
    WHERE false
    """,
    """
    CREATE VIEW IF NOT EXISTS study_approval_links AS
    SELECT NULL::VARCHAR AS nct_id, NULL::VARCHAR AS status, NULL::VARCHAR AS us_record_id,
           NULL::VARCHAR AS eu_record_id, NULL::VARCHAR AS ca_record_id,
           NULL::VARCHAR AS evidence_quote, NULL::VARCHAR AS reason, NULL::VARCHAR AS flags,
           NULL::VARCHAR AS paper_pmid, NULL::VARCHAR AS paper_status,
           NULL::VARCHAR AS met_primary_endpoint, NULL::BOOLEAN AS shared_paper,
           NULL::VARCHAR AS verified_by, NULL::VARCHAR AS model,
           NULL::VARCHAR AS prompt_version, NULL::VARCHAR AS verified_at
    WHERE false
    """,
    """
    CREATE VIEW IF NOT EXISTS study_drug_products AS
    SELECT NULL::VARCHAR AS nct_id, NULL::VARCHAR AS name_in_trial, NULL::VARCHAR AS generic_name,
           NULL::VARCHAR AS company_codes, NULL::VARCHAR AS treatment_type, NULL::VARCHAR AS acts_on,
           NULL::VARCHAR AS match_us, NULL::VARCHAR AS brand_us, NULL::VARCHAR AS record_us,
           NULL::VARCHAR AS approved_us, NULL::VARCHAR AS match_eu, NULL::VARCHAR AS brand_eu,
           NULL::VARCHAR AS record_eu, NULL::VARCHAR AS approved_eu, NULL::VARCHAR AS match_ca,
           NULL::VARCHAR AS brand_ca, NULL::VARCHAR AS record_ca, NULL::VARCHAR AS approved_ca
    WHERE false
    """,
    """
    CREATE VIEW IF NOT EXISTS regulatory_approvals AS
    SELECT NULL::VARCHAR AS agency, NULL::VARCHAR AS region, NULL::VARCHAR AS record_id,
           NULL::VARCHAR AS application_type, NULL::VARCHAR AS submission_class,
           NULL::BOOLEAN AS is_novel, NULL::VARCHAR AS brand_name,
           NULL::VARCHAR AS active_ingredients, NULL::VARCHAR AS sponsor,
           NULL::VARCHAR AS approval_date, NULL::INTEGER AS approval_year,
           NULL::VARCHAR AS marketing_status, NULL::VARCHAR AS url
    WHERE false
    """,
    """
    CREATE VIEW IF NOT EXISTS approval_trial_links AS
    SELECT NULL::VARCHAR AS region, NULL::VARCHAR AS record_id, NULL::VARCHAR AS nct_id,
           NULL::VARCHAR AS source, NULL::VARCHAR AS evidence_quote
    WHERE false
    """,
)


def run_query(con, name: str, filters: dict = None):
    con.execute(_EMPTY_CONDITION_CODES)
    for ddl in _EMPTY_REGISTRY_TABLES:
        con.execute(ddl)
    sql, args = build_query(name, filters)
    cur = con.execute(sql, args)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    if name in SINGLE_ROW_QUERIES:
        return dict(zip(cols, rows[0], strict=True)) if rows else {}
    return {"columns": cols, "rows": [list(r) for r in rows]}
