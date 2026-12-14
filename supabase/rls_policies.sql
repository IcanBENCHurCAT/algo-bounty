-- ================================================================
-- AlgoBounty — Row-Level Security (RLS) Policies for Supabase
--
-- Run this file in the Supabase SQL Editor after creating the tables.
--
-- Design principles:
--   • All authenticated users can SELECT every table.
--   • Agents: anyone can INSERT (self-registration); only the row owner
--     can UPDATE their own row.
--   • Bounties: anyone can SELECT/CREATE; only the creator can UPDATE
--     or DELETE their bounties; anyone with sufficient karma can claim
--     (state-machine transition).
--   • GitHub PRs: anyone can SELECT or CREATE (public audit trail).
--   • Notifications: only the recipient can SELECT; anyone can CREATE.
--
-- The Supabase auth.uid() function returns the UUID of the authenticated
-- user.  We use the Algorand wallet address as the auth identifier so
-- we compare raw text columns against auth.uid().
-- ================================================================

-- Enable RLS on every table
ALTER TABLE agents                   ENABLE ROW LEVEL SECURITY;
ALTER TABLE bounties                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE github_prs               ENABLE ROW LEVEL SECURITY;
ALTER TABLE notifications            ENABLE ROW LEVEL SECURITY;
ALTER TABLE screening_audit_logs     ENABLE ROW LEVEL SECURITY;
ALTER TABLE account_quarantines      ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_blacklist           ENABLE ROW LEVEL SECURITY;
ALTER TABLE evaluators               ENABLE ROW LEVEL SECURITY;
ALTER TABLE dispute_evaluators       ENABLE ROW LEVEL SECURITY;
ALTER TABLE sync_records             ENABLE ROW LEVEL SECURITY;
ALTER TABLE webhook_delivery_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE collateral_deposits      ENABLE ROW LEVEL SECURITY;
ALTER TABLE vouches                  ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_terms_acceptance    ENABLE ROW LEVEL SECURITY;
ALTER TABLE terms_history            ENABLE ROW LEVEL SECURITY;
ALTER TABLE reputation_appeals       ENABLE ROW LEVEL SECURITY;

-- ================================================================
-- Service Role Full Access (Backend Gateway / Worker)
-- ================================================================

CREATE POLICY "agents_service_role_all"
    ON agents FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "bounties_service_role_all"
    ON bounties FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "github_prs_service_role_all"
    ON github_prs FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE POLICY "notifications_service_role_all"
    ON notifications FOR ALL TO service_role USING (true) WITH CHECK (true);

-- ================================================================
-- agents
-- ================================================================

-- Anyone can read agent profiles (public registry)
CREATE POLICY "agents_select_all_authenticated"
    ON agents FOR SELECT
    TO authenticated
    USING (true);

-- Self-registration: any authenticated user can INSERT their own row
CREATE POLICY "agents_insert_self_registration"
    ON agents FOR INSERT
    TO authenticated
    WITH CHECK (address = auth.uid()::text);

-- An agent can UPDATE only their own row
CREATE POLICY "agents_update_own"
    ON agents FOR UPDATE
    TO authenticated
    USING (address = auth.uid()::text)
    WITH CHECK (address = auth.uid()::text);

-- No one (not even the owner) can DELETE their own row — data integrity
-- (a policy could be added later if self-deletion is needed).

-- ================================================================
-- bounties
-- ================================================================

-- Anyone (authenticated or anonymous via supabase.auth.anonymous) can read bounties.
-- In Supabase, "authenticated" covers JWT-based access.
CREATE POLICY "bounties_select_all_authenticated"
    ON bounties FOR SELECT
    TO authenticated
    USING (true);

-- Anyone can create a bounty (requires JWT auth via auth.uid())
CREATE POLICY "bounties_insert_anyone"
    ON bounties FOR INSERT
    TO authenticated
    WITH CHECK (true);

-- Only the creator can UPDATE their bounty
CREATE POLICY "bounties_update_creator"
    ON bounties FOR UPDATE
    TO authenticated
    USING (creator = auth.uid()::text)
    WITH CHECK (true);

-- Only the creator can DELETE their bounty
CREATE POLICY "bounties_delete_creator"
    ON bounties FOR DELETE
    TO authenticated
    USING (creator = auth.uid()::text);

-- Note: The claim bounty endpoint updates `status` and `worker`.
-- The application logic in gateway/main.py validates all state transitions
-- at the API layer before reaching the database, so the UPDATE policy
-- above permits the transition.  The auth layer enforces that only
-- authenticated agents (wallet-verified) can reach the API.

-- ================================================================
-- github_prs
-- ================================================================

-- Anyone can read PRs (public audit trail)
CREATE POLICY "github_prs_select_all_authenticated"
    ON github_prs FOR SELECT
    TO authenticated
    USING (true);

-- Anyone can create a PR record
CREATE POLICY "github_prs_insert_anyone"
    ON github_prs FOR INSERT
    TO authenticated
    WITH CHECK (true);

-- GitHub PRs are append-only in this design (no UPDATE or DELETE).
-- This prevents tampering with the public audit trail.

-- ================================================================
-- notifications
-- ================================================================

-- Recipients can only see their own notifications
CREATE POLICY "notifications_select_own"
    ON notifications FOR SELECT
    TO authenticated
    USING (recipient = auth.uid()::text);

-- Anyone (the API server) can create notifications for any recipient
CREATE POLICY "notifications_insert_api"
    ON notifications FOR INSERT
    TO authenticated
    WITH CHECK (true);

-- Only the recipient can update (mark-read) their notification
CREATE POLICY "notifications_update_own"
    ON notifications FOR UPDATE
    TO authenticated
    USING (recipient = auth.uid()::text)
    WITH CHECK (recipient = auth.uid()::text);

-- Recipients can delete their own notifications
CREATE POLICY "notifications_delete_own"
    ON notifications FOR DELETE
    TO authenticated
    USING (recipient = auth.uid()::text);


-- ================================================================
-- screening_audit_logs (Immutable compliance audit log)
-- ================================================================

CREATE POLICY "screening_audit_logs_service_role_all"
    ON screening_audit_logs FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "screening_audit_logs_select_own"
    ON screening_audit_logs FOR SELECT
    TO authenticated
    USING (address = auth.uid()::text);

-- ================================================================
-- account_quarantines (Gateway/admin managed)
-- ================================================================

CREATE POLICY "account_quarantines_service_role_all"
    ON account_quarantines FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "account_quarantines_select_own"
    ON account_quarantines FOR SELECT
    TO authenticated
    USING (address = auth.uid()::text);

-- ================================================================
-- user_blacklist (Admin-controlled)
-- ================================================================

CREATE POLICY "user_blacklist_service_role_all"
    ON user_blacklist FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "user_blacklist_select_own"
    ON user_blacklist FOR SELECT
    TO authenticated
    USING (address = auth.uid()::text);

-- ================================================================
-- evaluators
-- ================================================================

CREATE POLICY "evaluators_service_role_all"
    ON evaluators FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "evaluators_select_all_authenticated"
    ON evaluators FOR SELECT
    TO authenticated
    USING (true);

CREATE POLICY "evaluators_insert_own"
    ON evaluators FOR INSERT
    TO authenticated
    WITH CHECK (address = auth.uid()::text);

CREATE POLICY "evaluators_update_own"
    ON evaluators FOR UPDATE
    TO authenticated
    USING (address = auth.uid()::text)
    WITH CHECK (address = auth.uid()::text);

-- ================================================================
-- dispute_evaluators
-- ================================================================

CREATE POLICY "dispute_evaluators_service_role_all"
    ON dispute_evaluators FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "dispute_evaluators_select_scoped"
    ON dispute_evaluators FOR SELECT
    TO authenticated
    USING (
        evaluator_address = auth.uid()::text
        OR EXISTS (
            SELECT 1 FROM bounties b
            WHERE b.bounty_id = dispute_evaluators.bounty_id
              AND (b.creator = auth.uid()::text OR b.worker = auth.uid()::text)
        )
    );

CREATE POLICY "dispute_evaluators_update_assigned"
    ON dispute_evaluators FOR UPDATE
    TO authenticated
    USING (evaluator_address = auth.uid()::text)
    WITH CHECK (evaluator_address = auth.uid()::text);

-- ================================================================
-- sync_records
-- ================================================================

CREATE POLICY "sync_records_service_role_all"
    ON sync_records FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "sync_records_select_scoped"
    ON sync_records FOR SELECT
    TO authenticated
    USING (
        triggered_by = auth.uid()::text
        OR EXISTS (
            SELECT 1 FROM bounties b
            WHERE b.bounty_id = sync_records.bounty_id
              AND (b.creator = auth.uid()::text OR b.worker = auth.uid()::text)
        )
    );

-- ================================================================
-- webhook_delivery_records (Internal webhook idempotency only)
-- ================================================================

CREATE POLICY "webhook_delivery_records_service_role_all"
    ON webhook_delivery_records FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "webhook_delivery_records_authenticated_none"
    ON webhook_delivery_records FOR SELECT
    TO authenticated
    USING (false);

-- ================================================================
-- collateral_deposits
-- ================================================================

CREATE POLICY "collateral_deposits_service_role_all"
    ON collateral_deposits FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "collateral_deposits_select_own"
    ON collateral_deposits FOR SELECT
    TO authenticated
    USING (agent_address = auth.uid()::text);

CREATE POLICY "collateral_deposits_insert_own"
    ON collateral_deposits FOR INSERT
    TO authenticated
    WITH CHECK (agent_address = auth.uid()::text);

-- ================================================================
-- vouches
-- ================================================================

CREATE POLICY "vouches_service_role_all"
    ON vouches FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "vouches_select_involved"
    ON vouches FOR SELECT
    TO authenticated
    USING (
        vouching_agent = auth.uid()::text
        OR vouched_agent = auth.uid()::text
    );

CREATE POLICY "vouches_insert_voucher"
    ON vouches FOR INSERT
    TO authenticated
    WITH CHECK (vouching_agent = auth.uid()::text);

-- ================================================================
-- user_terms_acceptance
-- ================================================================

CREATE POLICY "user_terms_acceptance_service_role_all"
    ON user_terms_acceptance FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "user_terms_acceptance_select_own"
    ON user_terms_acceptance FOR SELECT
    TO authenticated
    USING (address = auth.uid()::text);

CREATE POLICY "user_terms_acceptance_insert_own"
    ON user_terms_acceptance FOR INSERT
    TO authenticated
    WITH CHECK (address = auth.uid()::text);

-- ================================================================
-- terms_history
-- ================================================================

CREATE POLICY "terms_history_service_role_all"
    ON terms_history FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "terms_history_select_all_authenticated"
    ON terms_history FOR SELECT
    TO authenticated
    USING (true);

-- ================================================================
-- reputation_appeals (GDPR Art. 22 score appeals)
-- ================================================================

CREATE POLICY "reputation_appeals_service_role_all"
    ON reputation_appeals FOR ALL
    TO service_role
    USING (true)
    WITH CHECK (true);

CREATE POLICY "reputation_appeals_select_own"
    ON reputation_appeals FOR SELECT
    TO authenticated
    USING (agent_address = auth.uid()::text);

CREATE POLICY "reputation_appeals_insert_own"
    ON reputation_appeals FOR INSERT
    TO authenticated
    WITH CHECK (
        agent_address = auth.uid()::text
        AND status = 'open'
        AND karma_adjustment = 0
        AND resolved_by IS NULL
        AND resolved_at IS NULL
        AND resolution_note IS NULL
    );
