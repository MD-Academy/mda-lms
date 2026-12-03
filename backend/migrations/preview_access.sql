alter table course_enrollments add column if not exists access_level text not null default 'full';
alter table course_enrollments drop constraint if exists course_enrollments_access_level_check;
alter table course_enrollments add constraint course_enrollments_access_level_check check (access_level in ('full','preview'));

alter table recordings add column if not exists is_sample boolean not null default false;
alter table materials add column if not exists is_sample boolean not null default false;
