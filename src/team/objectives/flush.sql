WITH measurements AS (
    SELECT scope,surface,outcome,ms,n,
        floor((extract(epoch FROM statement_timestamp())-age/1000.0)/60)::bigint AS minute
    FROM jsonb_to_recordset($1::jsonb)
    AS sample(scope text,surface text,outcome text,ms integer,n bigint,age bigint)
)
INSERT INTO cp_objective_minutes(scope,profile,minute,surface,outcome,upper_ms,total)
SELECT scope,$2,minute,surface,outcome,ms,sum(n)::bigint FROM measurements
GROUP BY scope,minute,surface,outcome,ms ORDER BY scope,minute,surface,outcome,ms
ON CONFLICT (scope,profile,minute,surface,outcome,upper_ms)
DO UPDATE SET total=cp_objective_minutes.total+excluded.total
