# ARC-28 & Indexer State Reconstruction Audit (`escrow.py`)

**Issue**: `IcanBENCHurCAT/algo-bounty#351` (Slice 1)  
**Contract Audited**: `escrow.py` (`EscrowContract`, AVM-12)  
**Constitutional Basis**: Rule 5.6 (Hosted Indexer Neutrality), Rule 5.11 (Database-less / Indexer-Only State), Rule 7.1 (Observability & Auditability), Rule 8.2 (Off-chain vs On-chain Metadata)

## 1. Executive Summary

All active escrow lifecycle transitions can be reconstructed deterministically from Algorand Indexer `appl` transaction logs and ARC-4 `application-args`, supplemented optionally by live application box reads while the application exists. However, our audit identified **3 gaps in `escrow.py`** that prevent 100% self-contained ARC-28 log-only reconstruction once an application is deleted, and which should be addressed in Slice 2 (`escrow.py`, gated behind `needs-human-review`):

1. **`delete_bounty()` emits no log event (`escrow.py:955-969`)**: Deletion must currently be inferred from `application-transaction["on-completion"] == "delete"`.
2. **Untyped raw `log(Bytes(...))` strings instead of ARC-28 `arc4.emit(...)` structs**: Current logs emit bare ASCII tags (e.g., `b"bounty_created"`, `b"work_approved"`) rather than 4-byte ARC-28 event selectors with ABI-encoded fields. Reconstructors must pair log tags with ARC-4 `application-args` and `tx.sender`.
3. **`platform_fee` TemplateVar is stored in box storage (`self.platform_fee`), not emitted in `bounty_created` logs**: While the application is alive, `platform_fee` is readable via `application_box_by_name(app_id, b"platform_fee")`, but after `delete_bounty()` only transaction-log history remains unless `platform_fee` is emitted at creation.

*Note on off-chain metadata (Constitution Rule 8.2)*: `description`, `repo_url`, `karma_requirement`, and off-chain `screening_status` are intentionally off-chain and are outside on-chain state reconstruction scope.

---

## 2. Complete `@arc4.abimethod` Audit Table

| Method | Pre-State -> Post-State | Logs Emitted (`escrow.py`) | Additional Txn / Box Data Needed | Status |
| :--- | :--- | :--- | :--- | :--- |
| `deploy()` (`create="require"`) | None -> Created | *(none)* | `created-application-index`, `sender` | OK (creation tracked by app index) |
| `create_bounty(bounty_id, escrow_amount, is_hitm, asset_id, review_days, mediator, treasury, gateway_address, authorized_app_id)` | Uninitialized -> `OPEN (0)` | `"bounty_created"`, `bounty_id` | ABI args `[1..9]` for amounts/roles/addresses; `platform_fee` box if live | **Partial** (`platform_fee` not logged) |
| `claim_bounty()` | `OPEN (0)` -> `CLAIMED (1)` | `"bounty_claimed"` | `txn.sender` (`worker`), `claim_deadline` / `claim_timestamp` | OK |
| `submit_work(proof_url, proof_data)` | `CLAIMED (1)` or `REJECTED (3)` -> `SUBMITTED (2)` | `"work_submitted"` or `"work_revise_submitted"` | ABI args `[1..2]` (`proof_url`, `proof_data`), increments `rejection_count` on revise | OK |
| `approve_work()` | `SUBMITTED (2)` -> `CLOSED (5)` (`PAYOUT`) | `"work_approved"` | `payout_type = "PAYOUT"` | OK |
| `reject_work(reason)` | `SUBMITTED (2)` -> `REJECTED (3)` | `"work_rejected"`, `reason` | Increments `rejection_count` | OK |
| `submit_dispute(reason)` | `SUBMITTED`/`REJECTED` -> `DISPUTED (4)` | `"dispute_submitted"`, `arb1`, `arb2`, `arb3` | `txn.sender` (`dispute_initiator`), ABI arg `[1]` (`reason`) | OK |
| `escalate_to_dispute()` | `REJECTED (3)` -> `DISPUTED (4)` | `"dispute_submitted"`, `arb1`, `arb2`, `arb3`, `"dispute_escalated"` | `txn.sender` (`dispute_initiator`), fixed reason `"max_rejections_escalation"` | OK |
| `vote_dispute(vote_option)` | `DISPUTED (4)` -> `DISPUTED` or `CLOSED (5)` | `"evaluator_voted"`, `sender`, `itob(vote_option)`; plus consensus log if resolved | Consensus log gives outcome (`agent_win` -> `PAYOUT`, `creator_win` -> `REFUND`, `split` -> `SPLIT`) | OK |
| `resolve_dispute(resolution, mediator_signature)` | `DISPUTED (4)` -> `CLOSED (5)` | `"dispute_resolved_agent_win"` or `"dispute_resolved_creator_win"` | Sets `PAYOUT` or `REFUND` | OK |
| `auto_resolve_creator_win()` | `DISPUTED (4)` -> `CLOSED (5)` (`REFUND`) | `"dispute_auto_resolved_creator_win"` | Sets `REFUND` | OK |
| `timeout_dispute()` | `DISPUTED (4)` -> `CLOSED (5)` (`SPLIT`) | `"dispute_timeout_split"` | Sets `SPLIT` | OK |
| `auto_release()` | `SUBMITTED (2)` -> `CLOSED (5)` (`PAYOUT`) | `"auto_released_hitm"` | Sets `PAYOUT` | OK |
| `claim_abandoned()` | `REJECTED (3)` -> `CLOSED (5)` (`REFUND`) | `"abandoned_refunded_creator"` | Sets `REFUND` | OK |
| `expire_claim()` | `CLAIMED (1)` -> `CLAIM_EXPIRED (7)` -> `OPEN (0)` | `"claim_expired"`, `bounty_id`, `worker`, `"karma_penalty_20"`, `"bounty_reopened"` | Resets `worker = None`, `rejection_count = 0`, `status = "open"` | OK |
| `github_verify(pr_url, test_hash, oidc_token)` | `SUBMITTED (2)` -> `SUBMITTED (2)` | `"github_verified"`, `bounty_id`, `"pending"` | ABI args `[1..2]` (`pr_url`, `test_hash`) | OK |
| `set_github_status(status)` | `SUBMITTED (2)` -> `SUBMITTED (2)` | `"github_status_updated"`, `status` | `logs[1]` (`pass`/`fail`/`pending`) | OK |
| `get_bounty_info()` | Read-only snapshot | `"bounty_info"`, `state`, `bounty_id`, `escrow_amount`, `creator`, `worker`, `rejection_count` | Self-contained snapshot log | OK |
| `register_evaluator(address)` | Pool update | `"evaluator_registered"`, `address.bytes` | Global evaluator pool event | OK |
| `deregister_evaluator(address)` | Pool update | `"evaluator_deregistered"`, `address.bytes` | Global evaluator pool event | OK |
| `delete_bounty()` (`DeleteApplication`) | `CLOSED (5)` -> Deleted | *(none)* | Must detect `on-completion == "delete"` | **Gap (#1)** |

---

## 3. Recommended Slice 2 Contract Enhancements (For Owner Review)

1. Emit `log(Bytes(b"bounty_deleted"))` inside `delete_bounty()` before closing out the contract.
2. Emit typed ARC-28 `arc4.emit(...)` events (starting with `BountyCreated` containing `bounty_id`, `escrow_amount`, `platform_fee`, `treasury_address`, `gateway_address`) so deleted-app reconstruction retains exact fee telemetry without box queries.
3. Add a bounded `gateway_registry` box structure with admin/governance registration and revocation per `#351` Slice 2.
