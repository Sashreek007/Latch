-- One row for each run. It follows from the run's events, and makes runs quick to find.
CREATE TABLE runs (
    id       uuid PRIMARY KEY,
    agent    text NOT NULL,
    status   text NOT NULL,
    next_seq integer NOT NULL DEFAULT 1 -- the number for its next event
);

-- What happened, in order. Rows are added and never changed.
CREATE TABLE events (
    run_id uuid NOT NULL REFERENCES runs (id),
    seq    integer NOT NULL,
    type   text NOT NULL GENERATED ALWAYS AS (data ->> 'type') STORED,
    data   jsonb NOT NULL,
    at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);
