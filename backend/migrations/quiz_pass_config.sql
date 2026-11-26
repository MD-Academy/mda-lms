-- Subject quizzes were hard-coded in app code to "exactly 10 questions, all
-- correct to pass" (mda-admin/js/subject.js REQUIRED_QUESTIONS=10, and a
-- matching `correct == total` check in the backend). Exams already solved
-- this generally with a `pass_threshold` column + a stored `passed` boolean
-- on attempts (see exams / exam_attempts) — mirror that onto quizzes instead
-- of inventing a new pattern. Defaults reproduce today's behavior exactly,
-- so no existing quiz or attempt changes until an admin edits a quiz.
-- Safe to re-run. Run in the Supabase SQL editor.

alter table quizzes add column if not exists required_question_count integer not null default 10;
alter table quizzes add column if not exists pass_threshold integer not null default 100;

alter table quiz_attempts add column if not exists passed boolean;
update quiz_attempts set passed = (score >= 100) where passed is null;
