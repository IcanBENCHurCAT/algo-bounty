// ─── Bounty ───────────────────────────────────────────────────────────────────

export type BountyStatus =
  | 'open'
  | 'claimed'
  | 'submitted'
  | 'approved'
  | 'disputed'
  | 'refunded'
  | 'closed'

export interface Bounty {
  bounty_id: string
  app_id: number | null
  status: BountyStatus
  creator: string
  worker: string | null
  amount: number // microALGO
  asset_id: number
  asset_name: string
  hitm: boolean
  deadline_round: number | null
  deadline_rounds_remaining: number | null
  deadline_timestamp: string | null
  description: string
  repo_url: string | null
  repo_labels: string[]
  karma_required: number
  created_at: string
  updated_at: string
  tags: string[]
  github_issue: number | null
  treasury_altered?: boolean
}

export interface BountyListResponse {
  bounties: Bounty[]
  total: number
  page: number
  limit: number
  has_more: boolean
}

export interface BountyFilters {
  status?: string
  hitm?: 'any' | 'true' | 'false'
  minAmount?: number // in ALGO (converted to microALGO for API)
  maxAmount?: number // in ALGO
  repo?: string
  minKarma?: number
  sortBy?: 'created_at' | 'amount' | 'karma_required' | 'deadline'
  page?: number
  limit?: number
  creator?: string
  worker?: string
  adminAddress?: string
}

// ─── Agent / Profile ──────────────────────────────────────────────────────────

export interface AgentProfile {
  address: string
  karma: number
  reputation_score: number
  bounties_created: number
  bounties_claimed: number
  bounties_completed: number
  bounties_disputed: number
  bounties_rejected: number
  novice_tier: boolean
  novice_count: number
  avg_review_time: string | null
  created_at: string
  updated_at: string
  steward_name?: string | null
  steward_email?: string | null
  steward_verified?: boolean
  steward_of_steward_address?: string | null
  steward_identity_hash?: string | null
  steward_vc_verified_at?: string | null
  steward_revoked?: boolean
  steward_revocation_reason?: string | null
  has_steward_vc?: boolean
}

export interface WorkerReputationMetrics {
  claimed_bounties: number
  completed_bounties: number
  disputes_lost: number
  splits: number
  total_rejections: number
  completion_rate: number
  decayed_completion_score: number
  quality_score: number
}

export interface CreatorReputationMetrics {
  created_bounties: number
  paid_bounties: number
  refunded_bounties: number
  splits: number
  total_rejections: number
  payout_rate: number
  decayed_reliability_score: number
  reliability_score: number
}

export interface TrustSignal {
  key: string
  category: string
  status: string
  weight: number
  impact: number
  explanation: string
}

export interface KyaScreeningSummary {
  status: string
  sanctions_match: boolean
  pep_match: boolean
  risk_score: number
  screened_at?: string | null
  screening_hash?: string | null
  action?: string | null
  reason?: string | null
  source: string
}

export interface StewardTrustSummary {
  steward_verified: boolean
  has_steward_vc: boolean
  steward_revoked: boolean
  steward_revocation_reason?: string | null
  steward_wallet_address?: string | null
  steward_identity_hash?: string | null
  steward_vc_verified_at?: string | null
  live_kya_verified?: boolean | null
}

export interface UnifiedAgentTrustProfile {
  address: string
  trust_score: number
  trust_tier: 'blocked' | 'high_risk' | 'unverified' | 'standard' | 'trusted' | 'verified_steward' | string
  computed_at: string
  raw_karma: number
  effective_karma: number
  active_quarantines: number
  open_appeals_count: number
  worker_metrics: WorkerReputationMetrics
  creator_metrics: CreatorReputationMetrics
  screening: KyaScreeningSummary
  steward: StewardTrustSummary
  signals: TrustSignal[]
}

// ─── Steward KYA / VC ─────────────────────────────────────────────────────────

export interface StewardRegisterPayload {
  steward_name: string
  steward_email: string
  steward_stablecoin_address?: string | null
  steward_wallet_address?: string | null
  steward_vc?: Record<string, unknown> | string | null
}

export interface StewardVerifyInitiateResponse {
  status: string
  attempt_id: string
  steward_wallet_address: string
  steward_email: string
}

export interface StewardVerifyPayload {
  steward_wallet_address?: string | null
  attempt_id?: string | null
  code?: string | null
  steward_vc?: Record<string, unknown> | string | null
}

export interface StewardVerifyResponse {
  status: string
  steward_verified: boolean
  steward_wallet_address: string
  steward_identity_hash: string
  steward_vc_verified_at: string
  steward_vc: Record<string, unknown>
}

export interface StewardDelegateResponse {
  status: string
  steward_wallet_address: string
  steward_identity_hash: string
  delegated_agent_address: string
  steward_verified: boolean
}

// ─── Auth ─────────────────────────────────────────────────────────────────────

export interface AuthChallenge {
  challenge: string
  expires_at: string
}

export interface AuthResponse {
  jwt: string
  address: string
  expires_at: string
  karma: number
}

export interface WalletAuthState {
  address: string | null
  connected: boolean
  walletType: string | null
  jwt: string | null
  karma: number
  profile: AgentProfile | null
  loading: boolean
  error: string | null
}

// ─── Notifications ────────────────────────────────────────────────────────────

export interface NotificationItem {
  id: number
  message: string
  read: boolean
  created_at: string
}

// ─── Escrow ───────────────────────────────────────────────────────────────────

export interface EscrowState {
  app_id: number
  bounty_id: string
  balance: number
  state: string
  payout_type: 'PAYOUT' | 'REFUND' | 'SPLIT' | null
  created_at: string
}

export interface EscrowTransaction {
  txid: string
  round: number
  type: string
  amount: number
  sender: string
  receiver: string
  note: string
  created_at: string
}

// ─── API Error ────────────────────────────────────────────────────────────────

export interface ApiError {
  code: string
  message: string
  details?: Record<string, unknown>
}

export class AlgoBountyError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly details?: Record<string, unknown>,
  ) {
    super(message)
    this.name = 'AlgoBountyError'
  }
}

// ─── SSE Events ───────────────────────────────────────────────────────────────

export type SseEventType =
  | 'bounty.created'
  | 'bounty.claimed'
  | 'bounty.submitted'
  | 'bounty.approved'
  | 'bounty.rejected'
  | 'bounty.disputed'
  | 'karma.updated'

export interface SseEvent {
  type: SseEventType
  data: {
    bounty_id?: string
    address?: string
    karma?: number
    [key: string]: unknown
  }
}

// ─── Create Bounty ────────────────────────────────────────────────────────────

export interface CreateBountyPayload {
  description: string
  amount: number // microALGO
  asset_id: number
  hitm: boolean
  deadline_rounds: number
  repo_url: string
  repo_labels: string[]
  karma_requirement: number
  tags: string[]
  github_issue?: number
  hitm_review_days?: number
}

export interface CreateBountyResponse {
  bounty_id: string
  app_id: number
  signed_txid: string
}

// ─── Fee Breakdown (FR-002, FR-004, FR-010) ─────────────────────────────────

export interface FeeBreakdown {
  escrow_amount: number
  developer_royalty: number
  platform_treasury: number
  gateway_fee?: number
  mediator_fee: number
  estimated_mediator_fee?: number
  claimant_payout: number
}

export interface FeeBreakdownDisplay {
  total: string
  developer_royalty: string
  platform_treasury: string
  gateway_fee?: string
  mediator_fee: string
  estimated_mediator_fee?: string
  claimant_payout: string
}

export interface TxnGenWithBreakdown {
  unsigned_txn: string
  unsigned_txns?: string[]
  fee_breakdown: FeeBreakdown
  fee_breakdown_display: FeeBreakdownDisplay
}
