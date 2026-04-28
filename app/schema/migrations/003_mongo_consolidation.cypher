// 003 — consolidate MongoDB collections into Neo4j
// PortalSession indexes
CREATE INDEX portal_session_lookup IF NOT EXISTS FOR (ps:PortalSession) ON (ps.student_email, ps.university_domain);
CREATE INDEX portal_session_email IF NOT EXISTS FOR (ps:PortalSession) ON (ps.student_email);
// PortalEmail indexes
CREATE INDEX portal_email_lookup IF NOT EXISTS FOR (pe:PortalEmail) ON (pe.student_email, pe.message_id);
CREATE INDEX portal_email_student IF NOT EXISTS FOR (pe:PortalEmail) ON (pe.student_email);
// AgentEvent indexes
CREATE INDEX agent_event_student IF NOT EXISTS FOR (ae:AgentEvent) ON (ae.student_email);
CREATE INDEX agent_event_status IF NOT EXISTS FOR (ae:AgentEvent) ON (ae.status);
CREATE INDEX agent_event_created IF NOT EXISTS FOR (ae:AgentEvent) ON (ae.created_at);
// AgentMemory index
CREATE INDEX agent_memory_key IF NOT EXISTS FOR (am:AgentMemory) ON (am.key);
// ConversationMessage indexes
CREATE INDEX convo_student IF NOT EXISTS FOR (cm:ConversationMessage) ON (cm.student_email);
CREATE INDEX convo_id IF NOT EXISTS FOR (cm:ConversationMessage) ON (cm.conversation_id);
// EmailDraft index
CREATE INDEX email_draft_student IF NOT EXISTS FOR (ed:EmailDraft) ON (ed.student_email);
// EmailAttachment index
CREATE INDEX email_attach_student IF NOT EXISTS FOR (ea:EmailAttachment) ON (ea.student_email)
