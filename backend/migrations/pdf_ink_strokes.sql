-- Apple-Pencil ink drawn directly on a PDF page, saved per student per page.
-- Mirrors the reading_progress.sql pattern exactly (same ownership model).
-- Safe to re-run. Run in the Supabase SQL editor.

create table if not exists pdf_ink_strokes (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references profiles(id) on delete cascade,
    storage_path text not null,          -- same key the reader is opened with
    page         int not null,
    strokes      jsonb not null default '[]'::jsonb,   -- [{color, width, points:[{x,y,p}]}], x/y/width normalized 0-1
    updated_at   timestamptz not null default now(),
    unique (user_id, storage_path, page)
);

create index if not exists idx_pdf_ink_strokes_user on pdf_ink_strokes(user_id);

grant select, insert, update on pdf_ink_strokes to authenticated;
grant all on pdf_ink_strokes to service_role;

alter table pdf_ink_strokes enable row level security;

-- A student reads and writes only their OWN ink. No delete policy — "Clear
-- page" is an UPDATE back to '[]', same philosophy as reading_progress.
drop policy if exists pis_own_select on pdf_ink_strokes;
create policy pis_own_select on pdf_ink_strokes for select using (user_id = auth.uid());

drop policy if exists pis_own_insert on pdf_ink_strokes;
create policy pis_own_insert on pdf_ink_strokes for insert with check (user_id = auth.uid());

drop policy if exists pis_own_update on pdf_ink_strokes;
create policy pis_own_update on pdf_ink_strokes for update using (user_id = auth.uid()) with check (user_id = auth.uid());
