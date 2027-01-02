-- Who did what, for people who look at it. Latch never decides anything by a worker's name.
ALTER TABLE runs
    ADD COLUMN worker   text, -- who has the run right now, or empty if nobody has it
    ADD COLUMN heard_at timestamptz; -- when that worker last said that it's still there
ALTER TABLE events
    ADD COLUMN worker text; -- who saved it, or empty if it wasn't a worker, or from before
