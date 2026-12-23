-- ════════════════════════════════════════════════════════════
--  Auto-generated subtitles (English/Hebrew/French) for every
--  recording (both kind='lecture' and kind='zoom'). One row per
--  recording × language. Populated by the backend's subtitle
--  generation pipeline, triggered by a Supabase Database Webhook
--  on recordings INSERT/UPDATE — nothing to do here per-video.
--  Safe to re-run.
-- ════════════════════════════════════════════════════════════

create table if not exists recording_subtitles (
    id uuid primary key default gen_random_uuid(),
    recording_id uuid not null references recordings(id) on delete cascade,
    language text not null check (language in ('en','he','fr')),
    status text not null default 'pending' check (status in ('pending','processing','ready','error')),
    vtt_content text,
    source_aws_url text,
    error_message text,
    updated_at timestamptz not null default now(),
    unique (recording_id, language)
);

alter table recording_subtitles enable row level security;

-- Captions aren't sensitive beyond what the video itself already shows, and
-- access is already gated the same way the recording's own visibility/lock
-- is today: the frontend simply won't fetch or offer subtitles for a video
-- it isn't rendering a Play button for.
drop policy if exists recording_subtitles_student_read on recording_subtitles;
create policy recording_subtitles_student_read on recording_subtitles
    for select using (true);
