-- Provision once on the target Firebird database during coordinated deployment.
-- Retain receipts indefinitely. No consumer startup executes this DDL.
CREATE TABLE VELIDE_EFFECT_RECEIPTS (
    EFFECT_KEY CHAR(64) NOT NULL PRIMARY KEY,
    PAYLOAD_HASH CHAR(64) NOT NULL
);
