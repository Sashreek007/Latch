-- What each try of an action has held, and what it really cost. That's only worked out from the
-- events, so it can't ever say something else than they do.
CREATE VIEW spending AS
SELECT run_id,
       action_id,
       budget,
       amount,                  -- what was set aside for it
       at,
       over_at,                 -- since when we know what it cost, or empty if it's still held
       CASE
           WHEN over_at IS NULL THEN NULL
           WHEN over_type = 'action_sent' THEN amount -- sent again, so the first try may be paid
           WHEN over_cost IS NOT NULL THEN over_cost
           WHEN over_outcome = 'happened' THEN amount
           ELSE 0
       END AS cost
FROM (
    SELECT run_id,
           data ->> 'action_id' AS action_id,
           type,
           data -> 'hold' ->> 'budget' AS budget,
           (data -> 'hold' ->> 'amount')::bigint AS amount,
           at,
           lead(at) OVER later AS over_at,
           lead(type) OVER later AS over_type,
           lead(data ->> 'outcome') OVER later AS over_outcome,
           lead((data ->> 'cost')::bigint) OVER later AS over_cost
    FROM events
    WHERE type = 'action_settled'
       OR (type = 'action_sent' AND data -> 'hold' ->> 'budget' IS NOT NULL)
       OR (type = 'action_unsure' AND data ->> 'cost' IS NOT NULL)
    WINDOW later AS (PARTITION BY run_id, data ->> 'action_id' ORDER BY seq)
) AS moments
WHERE type = 'action_sent';
