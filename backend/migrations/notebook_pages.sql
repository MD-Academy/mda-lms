-- A student's free-write "notebook" pages, written with Apple Pencil.
-- Scoped per course ('course:<course_id>') or, for the courseless global
-- Booklets area, the single shared literal scope 'booklets'.
-- Safe to re-run. Run in the Supabase SQL editor.

create table if not exists notebook_pages (
    id         uuid primary key default gen_random_uuid(),
    user_id    uuid not null references profiles(id) on delete cascade,
    scope      text not null,     -- 'course:<course_id>' or 'booklets'
    page_index int not null,
    strokes    jsonb not null default '[]'::jsonb,   -- [{color, width, points:[{x,y,p}]}], x/y/width normalized 0-1
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (user_id, scope, page_index)
);

create index if not exists idx_notebook_pages_user on notebook_pages(user_id);

grant select, insert, update, delete on notebook_pages to authenticated;
grant all on notebook_pages to service_role;

alter table notebook_pages enable row level security;

-- A student reads/writes/deletes only their OWN notebook pages. Unlike
-- pdf_ink_strokes, this table DOES get a delete policy — deleting a page is
-- a real feature here ("Add page" / "Delete page"), not just clearing ink.
drop policy if exists np_own_select on notebook_pages;
create policy np_own_select on notebook_pages for select using (user_id = auth.uid());

drop policy if exists np_own_insert on notebook_pages;
create policy np_own_insert on notebook_pages for insert with check (user_id = auth.uid());

drop policy if exists np_own_update on notebook_pages;
create policy np_own_update on notebook_pages for update using (user_id = auth.uid()) with check (user_id = auth.uid());

drop policy if exists np_own_delete on notebook_pages;
create policy np_own_delete on notebook_pages for delete using (user_id = auth.uid());
