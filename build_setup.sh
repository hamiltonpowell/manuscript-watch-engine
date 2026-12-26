#!/bin/sh
# Concatenate the migrations into the single SETUP.sql the owner pastes into Supabase.
cd "$(dirname "$0")/sql"
{
  echo "-- SETUP.sql — Manuscript Watch engine. Paste all of this into Supabase SQL Editor and tap Run."
  echo "-- It only ADDS things. Your existing tables, stars, hides and items are not changed."
  echo
  for f in 001_engine.sql 002_engine_role.sql 010_configure.sql 003_tiers.sql 004_notes.sql 099_report.sql; do
    echo "-- ======== $f ========"; cat "$f"; echo
  done
} > ../SETUP.sql
