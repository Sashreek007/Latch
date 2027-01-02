-- Where each action is. It follows from the events, and makes unsure actions quick to find.
CREATE TABLE actions (
    run_id    uuid NOT NULL REFERENCES runs (id),
    action_id text NOT NULL, -- a1 is the run's first action
    tool      text NOT NULL,
    status    text NOT NULL,
    PRIMARY KEY (run_id, action_id)
);

-- The actions of the runs that are already there.
INSERT INTO actions (run_id, action_id, tool, status)
SELECT planned.run_id,
       planned.data ->> 'action_id',
       planned.data ->> 'tool',
       CASE WHEN settled.seq IS NULL THEN 'planned' ELSE 'settled' END
FROM events AS planned
LEFT JOIN events AS settled
       ON settled.run_id = planned.run_id
      AND settled.type = 'action_settled'
      AND settled.data ->> 'action_id' = planned.data ->> 'action_id'
WHERE planned.type = 'action_planned';
