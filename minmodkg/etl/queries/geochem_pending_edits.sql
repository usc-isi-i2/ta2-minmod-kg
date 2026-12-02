-- edits not yet written back to the GeoChem JSON-LD or the triple store
SELECT count(*) FROM event_log WHERE NOT geochem_synced OR NOT geochem_kg_synced;
