-- FairBid sync fix: grant table privileges to signed-in users.
-- RLS policies already restrict each user to their own rows;
-- without these grants PostgREST returns HTTP 403.
grant select, insert, update, delete
  on public.library_entries
  to authenticated;
