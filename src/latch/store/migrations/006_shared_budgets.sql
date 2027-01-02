-- One try can hold money in two budgets: in the run's own, and in the one that all runs share.
ALTER TABLE holds DROP CONSTRAINT holds_pkey;
ALTER TABLE holds ADD PRIMARY KEY (run_id, action_id, try, budget_id);
