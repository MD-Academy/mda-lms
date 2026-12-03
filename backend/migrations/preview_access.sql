alter table course_enrollments add column if not exists access_level text not null default 'full';
alter table course_enrollments drop constraint if exists course_enrollments_access_level_check;
alter table course_enrollments add constraint course_enrollments_access_level_check check (access_level in ('full','preview'));

alter table recordings add column if not exists is_sample boolean not null default false;
alter table materials add column if not exists is_sample boolean not null default false;

-- Live class join links (meeting_links): previously granted to ANY enrollment,
-- including preview-tier. A preview-access student should never get a real
-- Zoom join link. Same policy as course_enrollments_expiry.sql's version,
-- with one added condition.
drop policy if exists meeting_links_student_read on meeting_links;
create policy meeting_links_student_read on meeting_links
    for select using (
        is_visible = true
        and exists (
            select 1
              from course_enrollments ce
              join courses c on c.id = meeting_links.course_id
             where ce.course_id = meeting_links.course_id
               and ce.student_id = auth.uid()
               and (coalesce(ce.access_level, 'full') = 'full')
               and c.is_visible = true
               and (c.expires_at is null or c.expires_at >= current_date)
               and (ce.expires_at is null or ce.expires_at >= current_date)
        )
    );
