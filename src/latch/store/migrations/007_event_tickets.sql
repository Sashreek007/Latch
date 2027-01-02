-- With which ticket each event was saved. So everybody can see that no old worker has saved one.
ALTER TABLE events
    ADD COLUMN ticket integer; -- empty for the events from before
