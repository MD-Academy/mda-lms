-- Adds two things the Moodle importer never captured before:
--   - explanation: Moodle's <generalfeedback>, shown to students after they
--     review an exam/quiz attempt.
--   - images: URLs for embedded stem/answer images, extracted from Moodle's
--     base64 <file> attachments at import time instead of skipping the
--     question outright. Rendered as plain <img src> elements, never via
--     innerHTML, since question/explanation text stays escaped plain text
--     everywhere it's shown (see take-exam.html etc.) — images are a
--     separate list, not inline HTML, so nothing here reopens XSS risk.
-- exam_questions/quiz_questions store independent COPIES of a question (not
-- references to question_bank), matching the existing design, so both
-- columns are mirrored onto them too.
-- Safe to re-run. Run in the Supabase SQL editor.

alter table question_bank add column if not exists explanation text;
alter table question_bank add column if not exists images jsonb not null default '[]'::jsonb;

alter table exam_questions add column if not exists explanation text;
alter table exam_questions add column if not exists images jsonb not null default '[]'::jsonb;

alter table quiz_questions add column if not exists explanation text;
alter table quiz_questions add column if not exists images jsonb not null default '[]'::jsonb;

-- Public bucket for extracted question/answer images — same "plain public
-- URL" trust model already used for other non-sensitive images (e.g. course
-- banners), and only ever written by the backend's service-role key.
insert into storage.buckets (id, name, public)
values ('question-images', 'question-images', true)
on conflict (id) do nothing;
