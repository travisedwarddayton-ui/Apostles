// Migration 001: Golden record constraints + indexes
// Idempotent — safe to run multiple times

// Uniqueness constraints (deduplication)
CREATE CONSTRAINT deadline_id IF NOT EXISTS FOR (d:Deadline) REQUIRE d.id IS UNIQUE;
CREATE CONSTRAINT schedule_id IF NOT EXISTS FOR (s:ScheduleChange) REQUIRE s.id IS UNIQUE;
CREATE CONSTRAINT financial_id IF NOT EXISTS FOR (f:FinancialEvent) REQUIRE f.id IS UNIQUE;
CREATE CONSTRAINT grade_id IF NOT EXISTS FOR (g:GradeUpdate) REQUIRE g.id IS UNIQUE;
CREATE CONSTRAINT action_id IF NOT EXISTS FOR (a:ActionItem) REQUIRE a.id IS UNIQUE;
CREATE CONSTRAINT alert_id IF NOT EXISTS FOR (a:StudentAlert) REQUIRE a.id IS UNIQUE;

// Student isolation indexes
CREATE INDEX deadline_student IF NOT EXISTS FOR (d:Deadline) ON (d.student_email);
CREATE INDEX schedule_student IF NOT EXISTS FOR (s:ScheduleChange) ON (s.student_email);
CREATE INDEX financial_student IF NOT EXISTS FOR (f:FinancialEvent) ON (f.student_email);
CREATE INDEX grade_student IF NOT EXISTS FOR (g:GradeUpdate) ON (g.student_email);
CREATE INDEX action_student IF NOT EXISTS FOR (a:ActionItem) ON (a.student_email);
CREATE INDEX alert_student IF NOT EXISTS FOR (a:StudentAlert) ON (a.student_email);

// Mining state
CREATE INDEX email_mined IF NOT EXISTS FOR (e:EmailThread) ON (e.mined_at);

// Time-based queries
CREATE INDEX deadline_due IF NOT EXISTS FOR (d:Deadline) ON (d.due_date);
CREATE INDEX alert_created IF NOT EXISTS FOR (a:StudentAlert) ON (a.created_at);
CREATE INDEX financial_due IF NOT EXISTS FOR (f:FinancialEvent) ON (f.due_date);
CREATE INDEX alert_status IF NOT EXISTS FOR (a:StudentAlert) ON (a.status);
