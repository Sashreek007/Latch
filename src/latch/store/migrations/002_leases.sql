-- When a worker may take a run. It borrows the run for a while, and that's called a lease.
ALTER TABLE runs
    ADD COLUMN wake_at       timestamptz NOT NULL DEFAULT now(), -- not before this time
    ADD COLUMN lease_ends_at timestamptz; -- it's borrowed until then, or empty if it isn't
