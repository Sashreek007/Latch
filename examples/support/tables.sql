-- The mug shop's own table. Latch doesn't know about it, only the shop's tools do.
CREATE TABLE notes (
    id           bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    order_number integer NOT NULL,
    text         text NOT NULL
);
