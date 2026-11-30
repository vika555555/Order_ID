-- SQLite 3.38+ (JSON functions).
PRAGMA integrity_check;

-- Coverage is anchored on all raw FO1 rows, including rows without a mapping.
WITH baseline AS (SELECT count(*) AS n FROM source WHERE system='FO1'),
counts AS (
    SELECT
        coalesce(sum(CASE WHEN strict_front=1 THEN fo1 END),0) AS direct_fo,
        coalesce(sum(CASE WHEN strict_front=1 AND matched=1 AND bo1<=1 AND bo2<=1 THEN fo1 END),0) AS direct,
        coalesce(sum(CASE WHEN matched=1 THEN fo1 END),0) AS aggregated,
        coalesce(sum(CASE WHEN fo1>0 AND fo2>0 AND bo1>0 AND bo2>0 THEN fo1 END),0) AS all_four
    FROM mart
)
SELECT n AS all_fo1, direct_fo, direct,
       round(100.0*direct/nullif(n,0),2) AS direct_pct,
       CASE WHEN n>0 AND 100*direct>=60*n THEN 'PASS' ELSE 'FAIL' END AS target_60_percent,
       aggregated, round(100.0*aggregated/nullif(n,0),2) AS aggregated_pct, all_four
FROM counts CROSS JOIN baseline;

SELECT count(*) - count(DISTINCT global_id) AS duplicate_global_id FROM mart;
SELECT value AS etl_seconds, CASE WHEN CAST(value AS REAL)<=180 THEN 'PASS' ELSE 'FAIL' END AS target_180_seconds
FROM metrics WHERE key='etl_seconds';

SELECT s.system, count(*) AS source_rows, count(m.global_id) AS mapped_rows
FROM source s LEFT JOIN mapping m USING(system,row_no) GROUP BY s.system;

SELECT code, count(*) AS events FROM anomaly GROUP BY code ORDER BY events DESC;
SELECT system,row_no,local_id,global_id,code,field,value,expected,explanation
FROM anomaly WHERE code IN ('broken_ref','global_conflict','partial_back','no_back')
ORDER BY code,system,row_no;

-- Mapping trace of one complex deal. Child positions and cashflows stay separate.
SELECT system,row_no,local_id,method,parent_id
FROM mapping
WHERE global_id=(SELECT global_id FROM mart WHERE fo2>1 ORDER BY global_id LIMIT 1)
ORDER BY system,row_no;

SELECT id,at,system,row_no,field,old,new,reason FROM audit ORDER BY id;

-- Reconcile the stored mart against counts calculated from mapping.
WITH counts AS (
    SELECT global_id, sum(system='FO1') AS fo1, sum(system='FO2') AS fo2,
           sum(system='BO1') AS bo1, sum(system='BO2') AS bo2,
           sum(system='BO1_portfolio') AS portfolio, sum(system='BO2_cashflows') AS cashflows
    FROM mapping GROUP BY global_id
)
SELECT (
    SELECT count(*) FROM counts c LEFT JOIN mart m USING(global_id)
    WHERE m.global_id IS NULL OR c.fo1<>m.fo1 OR c.fo2<>m.fo2 OR c.bo1<>m.bo1 OR c.bo2<>m.bo2
       OR c.portfolio<>m.portfolio OR c.cashflows<>m.cashflows
       OR m.strict_front<>(c.fo1=1 AND c.fo2=1)
       OR m.matched<>(c.fo1>0 AND c.fo2>0 AND (c.bo1+c.bo2)>0)
) + (
    SELECT count(*) FROM mart m LEFT JOIN counts c USING(global_id) WHERE c.global_id IS NULL
) AS mart_mapping_errors;

-- Validate direct-link rules against normalized reference and parent records.
WITH edges AS (
    SELECT m.*, n.data,
           CASE m.system
             WHEN 'FO2' THEN 'FO1'
             WHEN 'BO1_portfolio' THEN 'BO1'
             WHEN 'BO2_cashflows' THEN 'BO2'
             ELSE 'FO2'
           END AS parent_system,
           CASE WHEN m.system='FO2' THEN '$.fo1_deal_id' ELSE '$.fo2_deal_id' END AS ref_path
    FROM mapping m LEFT JOIN normalized n USING(system,row_no)
    WHERE m.method IN ('reference','component')
)
SELECT count(*) AS direct_link_errors
FROM edges e LEFT JOIN mapping p ON p.system=e.parent_system AND p.local_id=e.parent_id
WHERE e.data IS NULL OR p.global_id IS NULL OR p.global_id<>e.global_id
   OR e.parent_id IS NOT CASE WHEN e.method='component' THEN e.local_id ELSE json_extract(e.data,e.ref_path) END;

-- Display the original IDs and normalized references used for one complex deal.
SELECT m.global_id, m.system, m.row_no, m.local_id, m.method, m.parent_id,
       json_extract(s.raw,'$.global_id') AS source_global_id,
       json_extract(n.data,'$.global_id') AS normalized_global_id,
       json_extract(n.data,'$.fo1_deal_id') AS fo1_ref,
       json_extract(n.data,'$.fo2_deal_id') AS fo2_ref
FROM mapping m JOIN source s USING(system,row_no) JOIN normalized n USING(system,row_no)
WHERE m.global_id=(SELECT global_id FROM mart WHERE fo2>1 ORDER BY global_id LIMIT 1)
ORDER BY CASE m.system WHEN 'FO1' THEN 0 WHEN 'FO2' THEN 1 WHEN 'BO1' THEN 2 WHEN 'BO2' THEN 3 ELSE 4 END,m.row_no;

