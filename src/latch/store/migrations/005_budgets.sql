-- How much may be spent. All amounts of money are in millionths of a dollar.
CREATE TABLE budgets (
    id     bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    run_id uuid REFERENCES runs (id), -- empty if many runs share it
    name   text NOT NULL,
    most   bigint NOT NULL CHECK (most >= 0),
    held   bigint NOT NULL DEFAULT 0 CHECK (held >= 0), -- set aside for actions that aren't over
    spent  bigint NOT NULL DEFAULT 0 CHECK (spent >= 0),
    UNIQUE NULLS NOT DISTINCT (run_id, name)
);

-- The money for one try of an action.
CREATE TABLE holds (
    run_id    uuid NOT NULL,
    action_id text NOT NULL,
    try       integer NOT NULL,
    budget_id bigint NOT NULL REFERENCES budgets (id),
    amount    bigint NOT NULL CHECK (amount >= 0),
    status    text NOT NULL, -- held, then spent or released
    PRIMARY KEY (run_id, action_id, try),
    FOREIGN KEY (run_id, action_id) REFERENCES actions (run_id, action_id)
);
