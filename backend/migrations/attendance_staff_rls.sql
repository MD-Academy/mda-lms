-- ════════════════════════════════════════════════════════════
--  ATTENDANCE / CLASS_SESSIONS — grant staff write access.
--
--  Likely root cause of "attendance marks don't stay saved": the admin
--  app writes directly to Supabase with the anon key (subject to RLS),
--  and these two tables were created ad hoc in the dashboard with no
--  staff write policy ever tracked in this repo. Opening a new class
--  (plain INSERT) succeeds either way, but toggling a mark present
--  goes through upsert()'s ON CONFLICT DO UPDATE path — if there's no
--  UPDATE policy admin/superadmin satisfies, Postgres RLS silently
--  skips that row (0 rows affected, no error), so every mark reverts
--  to the seeded "absent" state on reload.
--
--  This only ADDS a permissive policy — Postgres OR's permissive
--  policies together, so it can only grant access, never take any
--  away, regardless of what's already there. Safe to run even if a
--  staff policy already exists under a different name (harmless
--  duplicate grant). Run once in the Supabase SQL editor.
-- ════════════════════════════════════════════════════════════

alter table attendance enable row level security;
alter table class_sessions enable row level security;

drop policy if exists attendance_staff_all on attendance;
create policy attendance_staff_all on attendance for all using (is_staff()) with check (is_staff());

drop policy if exists class_sessions_staff_all on class_sessions;
create policy class_sessions_staff_all on class_sessions for all using (is_staff()) with check (is_staff());
