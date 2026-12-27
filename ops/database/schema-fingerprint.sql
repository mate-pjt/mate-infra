-- public 스키마의 표·색인·제약·트리거·함수를 한 줄씩 낸다. 두 DB의 결과를 diff로 비교한다.
-- 덤프를 거치면 같은 CHECK 식의 형 변환 표기만 달라지므로 그 표기는 지우고 비교한다.
SELECT kind || '|' || name || '|' || md5(regexp_replace(translate(
         replace(replace(replace(body, '::character varying', ''), '::text[]', ''), '::text', ''), '()', ''), '\s+', ' ', 'g')) AS line
FROM (
  SELECT 'col' AS kind, c.relname || '.' || a.attname AS name,
         concat_ws('|', row_number() OVER (PARTITION BY c.oid ORDER BY a.attnum), format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated) AS body
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
  WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
  UNION ALL SELECT 'idx', indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'
  UNION ALL SELECT 'con', conrelid::regclass || '.' || conname, pg_get_constraintdef(oid) || convalidated FROM pg_constraint WHERE connamespace = 'public'::regnamespace
  UNION ALL SELECT 'trg', tgrelid::regclass || '.' || tgname, pg_get_triggerdef(oid) || tgenabled::text FROM pg_trigger WHERE NOT tgisinternal
  UNION ALL SELECT 'fun', p.oid::regprocedure::text, pg_get_functiondef(p.oid) FROM pg_proc p
    WHERE p.pronamespace = 'public'::regnamespace AND p.prokind IN ('f', 'p') AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
  UNION ALL SELECT 'rel', relname, concat_ws('|', relkind, reloptions, relrowsecurity) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind <> 'i'
  UNION ALL SELECT 'ext', extname, extversion FROM pg_extension
) items
ORDER BY (kind || name) COLLATE "C";
