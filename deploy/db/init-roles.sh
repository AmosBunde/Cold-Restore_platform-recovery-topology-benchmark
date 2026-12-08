#!/bin/sh
# Runs once, when the database is first created. One role per service, each with the
# least it needs. Passwords come from mounted secret files.
set -eu
pw() { cat "/run/secrets/$1"; }
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE ROLE cr_ingest LOGIN PASSWORD '$(pw ingest_password)';
CREATE ROLE cr_events LOGIN PASSWORD '$(pw events_password)';
CREATE ROLE cr_api    LOGIN PASSWORD '$(pw api_password)';
CREATE ROLE cr_backup LOGIN REPLICATION PASSWORD '$(pw backup_password)';
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO cr_ingest, cr_events, cr_api;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC;
SQL
