-- Problem 6 acceptance: the site corrections list
-- (ta2-minmod-data data/corrections/site.csv, applied by the merge) and the
-- last Oregon commodity rows. The records Adriana's 2026-11-21 prod report
-- found still wrong. Read-only: plain SELECTs. Run against the kgrel Postgres
-- after the ETL has rebuilt the merged tables; every row expects 0.
--
-- If the statickg workdir's merge cache is not merge-v112 (or later), the
-- merge did not re-run and nothing here will have changed.

SELECT 'Tagaung Taung latitude out of range' AS metric, count(*) AS value, '0' AS expected
FROM mineral_site
WHERE site_id = 'site__doi-org-10-5382-econgeo-4950__tagaung-taung__usc'
  AND abs((convert_from(location_view, 'UTF8')::jsonb ->> 'lat')::float8) > 90
UNION ALL
SELECT 'BAFEX site still in Gauteng (Q5890)', count(*), '0'
FROM mineral_site
WHERE site_id = 'site__api-cdr-land-v1-docs-documents__02565ff6cb99aa7ed67aeef0dc998626098054c0d81e26bceca582b53a1153e85f__inferlink'
  AND convert_from(location_view, 'UTF8')::jsonb -> 'state_or_province' ? 'Q5890'
UNION ALL
SELECT 'Oregon S -> Sulfur / SC -> Scandium, other than Last Chance', count(*), '0'
FROM mineral_site AS s
CROSS JOIN LATERAL jsonb_array_elements(convert_from(s.inventories, 'UTF8')::jsonb) AS i (v)
WHERE s.source_id = 'http://www.oregongeology.org'
  AND s.site_id <> 'site__www-oregongeology-org__id-04514__umn'
  AND ((i.v -> 'commodity' ->> 'observed_name' = 'S' AND i.v -> 'commodity' ->> 'normalized_uri' LIKE '%/Q633')
    OR (i.v -> 'commodity' ->> 'observed_name' = 'SC' AND i.v -> 'commodity' ->> 'normalized_uri' LIKE '%/Q607'));
