-- Every claim gets the next number. A worker with an old number has lost the run.
ALTER TABLE runs
    ADD COLUMN ticket integer NOT NULL DEFAULT 0;
