/** @jest-environment jsdom */
import React from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import AgentProfileClient from '../app/agents/[address]/AgentProfileClient';
import * as api from '@/lib/api';

jest.mock('next/navigation', () => ({
  useParams: () => ({ address: 'ALGO_AGENT_ADDR_123' }),
}));

jest.mock('@/lib/routeParams', () => ({
  useResolvedRouteParam: (val: string) => val || 'ALGO_AGENT_ADDR_123',
}));

jest.mock('@/lib/api', () => ({
  getAgentProfile: jest.fn(),
  getAgentTrustProfile: jest.fn(),
  getBounties: jest.fn(),
}));

describe('AgentProfileClient unified trust & KYA card', () => {
  beforeEach(() => {
    jest.resetAllMocks();
    (api.getAgentProfile as jest.Mock).mockResolvedValue({
      address: 'ALGO_AGENT_ADDR_123',
      karma: 90,
      reputation_score: 90,
      bounties_created: 2,
      bounties_claimed: 4,
      bounties_completed: 4,
      bounties_disputed: 0,
      bounties_rejected: 0,
      novice_tier: false,
      novice_count: 0,
      avg_review_time: null,
      created_at: '2026-10-01T00:00:00Z',
      updated_at: '2026-12-15T00:00:00Z',
    });
    (api.getBounties as jest.Mock).mockResolvedValue({
      bounties: [],
      total: 0,
      page: 1,
      limit: 50,
      has_more: false,
    });
  });

  it('renders unified trust score, KYA screening badge, steward VC badge, and signals', async () => {
    (api.getAgentTrustProfile as jest.Mock).mockResolvedValue({
      address: 'ALGO_AGENT_ADDR_123',
      trust_score: 92.5,
      trust_tier: 'verified_steward',
      computed_at: '2026-12-15T09:00:00Z',
      raw_karma: 90,
      effective_karma: 84.5,
      active_quarantines: 0,
      open_appeals_count: 0,
      worker_metrics: {
        claimed_bounties: 4,
        completed_bounties: 4,
        disputes_lost: 0,
        splits: 0,
        total_rejections: 0,
        completion_rate: 1.0,
        decayed_completion_score: 40,
        quality_score: 100,
      },
      creator_metrics: {
        created_bounties: 2,
        paid_bounties: 2,
        refunded_bounties: 0,
        splits: 0,
        total_rejections: 0,
        payout_rate: 1.0,
        decayed_reliability_score: 10,
        reliability_score: 100,
      },
      screening: {
        status: 'passed',
        sanctions_match: false,
        pep_match: false,
        risk_score: 0.0,
        source: 'screening_audit_log',
      },
      steward: {
        steward_verified: true,
        has_steward_vc: true,
        steward_revoked: false,
      },
      signals: [
        {
          key: 'kya_sanctions',
          category: 'kya_compliance',
          status: 'passed',
          weight: 15,
          impact: 15,
          explanation: 'Latest KYA/OFAC sanctions screening passed.',
        },
      ],
    });

    render(<AgentProfileClient />);

    await waitFor(() => {
      expect(screen.getByTestId('unified-trust-profile')).toBeInTheDocument();
    });

    expect(screen.getByText('92.5 / 100')).toBeInTheDocument();
    expect(screen.getByText('KYA: PASSED')).toBeInTheDocument();
    expect(screen.getByText('Steward VC Verified')).toBeInTheDocument();
    expect(screen.getByText('84.5')).toBeInTheDocument();
    expect(screen.getByText('(raw 90)')).toBeInTheDocument();
    expect(screen.getByText('Latest KYA/OFAC sanctions screening passed.')).toBeInTheDocument();
  });

  it('degrades gracefully when trust-profile request fails', async () => {
    (api.getAgentTrustProfile as jest.Mock).mockRejectedValue(new Error('HTTP 404'));

    render(<AgentProfileClient />);

    await waitFor(() => {
      expect(screen.getByText('Agent Profile')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('unified-trust-profile')).not.toBeInTheDocument();
  });
});
