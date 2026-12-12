import os
import logging
from typing import Optional

logger = logging.getLogger(__name__)

class Config:
    """
    Centralized configuration and secret management for the AlgoBounty Gateway.

    Currently fetches from environment variables, but designed to be easily
    extended with a real secret manager (e.g., GCP Secret Manager).
    """

    @staticmethod
    def get_secret(key: str, default: str = None) -> str:
        """
        Fetch a secret by key.
        In production, this could call an external secret manager API.
        """
        # Placeholder for real secret manager integration
        # if ENV == "production":
        #    return secret_manager.get(key)

        val = os.environ.get(key, default)
        if isinstance(val, str):
            val = val.strip()
        if not val and not default:
            logger.warning(f"Secret {key} is not set in environment.")
        return val

    @property
    def SECRET_KEY(self) -> str:
        val = self.get_secret("SECRET_KEY")
        if self.ALGORAND_NETWORK in ("testnet", "mainnet") and not val:
            raise RuntimeError("SECRET_KEY must be set in testnet/mainnet")
        return val

    @property
    def GITHUB_TOKEN(self) -> str:
        val = self.get_secret("GITHUB_TOKEN")
        if self.ALGORAND_NETWORK in ("testnet", "mainnet") and not val:
            raise RuntimeError("GITHUB_TOKEN must be set in testnet/mainnet")
        return val

    @property
    def GITHUB_APP_ID(self) -> str:
        return self.get_secret("GITHUB_APP_ID")

    @property
    def GITHUB_CLIENT_ID(self) -> str:
        return self.get_secret("GITHUB_CLIENT_ID")

    @property
    def GITHUB_PRIVATE_KEY(self) -> str:
        return self.get_secret("GITHUB_PRIVATE_KEY")

    @property
    def GITHUB_INSTALLATION_ID(self) -> str:
        return self.get_secret("GITHUB_INSTALLATION_ID")

    @property
    def PLATFORM_PRIVATE_KEY(self) -> str:
        val = self.get_secret("PLATFORM_PRIVATE_KEY")
        if self.ALGORAND_NETWORK in ("testnet", "mainnet") and not val:
            raise RuntimeError("PLATFORM_PRIVATE_KEY must be set in testnet/mainnet")
        return val

    @property
    def GITHUB_WEBHOOK_SECRET(self) -> str:
        val = self.get_secret("GITHUB_WEBHOOK_SECRET")
        if self.ALGORAND_NETWORK in ("testnet", "mainnet") and not val:
            raise RuntimeError("GITHUB_WEBHOOK_SECRET must be set in testnet/mainnet")
        return val

    @property
    def WEBHOOK_API_KEY(self) -> str:
        val = self.get_secret("WEBHOOK_API_KEY")
        if self.ALGORAND_NETWORK in ("testnet", "mainnet") and not val:
            raise RuntimeError("WEBHOOK_API_KEY must be set in testnet/mainnet")
        return val

    @property
    def ALGORAND_NETWORK(self) -> str:
        return self.get_secret("ALGORAND_NETWORK", "testnet")

    @property
    def TREASURY_ADDRESS(self) -> str:
        addr = self.get_secret("TREASURY_ADDRESS")
        if addr:
            return addr
        from gateway.algod_client import get_default_account
        acct = get_default_account()
        return acct.address if acct else ""

    @property
    def SUPABASE_URL(self) -> str:
        return self.get_secret("SUPABASE_URL")

    @property
    def DATABASE_URL(self) -> str:
        return self.get_secret("DATABASE_URL")

    @property
    def ESCROW_TEMPLATE_APP_ID(self) -> int:
        val = self.get_secret("ESCROW_TEMPLATE_APP_ID", "0")
        try:
            return int(val)
        except ValueError:
            return 0

    @property
    def ADMIN_ADDRESS(self) -> str:
        addr = self.get_secret("ADMIN_ADDRESS")
        if addr:
            return addr
        return self.TREASURY_ADDRESS

    REQUIRE_SCREENING: bool = False
    _require_screening: Optional[bool] = None

    @property
    def REQUIRE_SCREENING(self) -> bool:
        if self._require_screening is not None:
            return self._require_screening
        raw = os.environ.get("REQUIRE_SCREENING")
        if raw is None:
            return self.ALGORAND_NETWORK == "mainnet"
        return raw.strip().lower() in ("true", "1", "yes")

    @REQUIRE_SCREENING.setter
    def REQUIRE_SCREENING(self, val: bool):
        self._require_screening = bool(val)

    @REQUIRE_SCREENING.deleter
    def REQUIRE_SCREENING(self):
        self._require_screening = None

    _require_steward_vc: Optional[bool] = None

    @property
    def REQUIRE_STEWARD_VC(self) -> bool:
        if self._require_steward_vc is not None:
            return self._require_steward_vc
        raw = os.environ.get("REQUIRE_STEWARD_VC")
        if raw is None:
            return self.ALGORAND_NETWORK != "sandbox"
        return raw.strip().lower() in ("true", "1", "yes")

    @REQUIRE_STEWARD_VC.setter
    def REQUIRE_STEWARD_VC(self, val: bool):
        self._require_steward_vc = bool(val)

    @REQUIRE_STEWARD_VC.deleter
    def REQUIRE_STEWARD_VC(self):
        self._require_steward_vc = None

    @property
    def KYA_SERVICE_URL(self) -> str:
        return self.get_secret("KYA_SERVICE_URL", "http://localhost:8001")

    @property
    def KYA_API_KEY(self) -> str:
        return self.get_secret("KYA_API_KEY", "")

    @property
    def KYA_PUBLIC_KEY(self) -> str:
        return self.get_secret("KYA_PUBLIC_KEY", "")

    @staticmethod
    def _get_non_negative_int_env(key: str, default: int) -> int:
        """Read a non-negative integer from an env var, falling back to default."""
        raw = os.environ.get(key)
        if raw is not None:
            stripped = raw.strip()
            if stripped:
                try:
                    val = int(stripped)
                    if val >= 0:
                        return val
                except ValueError:
                    pass
        return default

    @property
    def MIN_BOUNTY_AMOUNT_MICROALGO(self) -> int:
        """Minimum bounty floor in microALGO (0 in sandbox, 10 ALGO on testnet/mainnet)."""
        default = 0 if self.ALGORAND_NETWORK == "sandbox" else 10_000_000
        return self._get_non_negative_int_env("MIN_BOUNTY_AMOUNT_MICROALGO", default)

    @property
    def MAX_OPEN_BOUNTIES_PER_CREATOR(self) -> int:
        """Max concurrent open bounties per low-karma creator (0 disabled in sandbox, 5 otherwise)."""
        default = 0 if self.ALGORAND_NETWORK == "sandbox" else 5
        return self._get_non_negative_int_env("MAX_OPEN_BOUNTIES_PER_CREATOR", default)

    @property
    def ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD(self) -> int:
        """Minimum karma required to bypass concurrent open-bounty caps."""
        return self._get_non_negative_int_env("ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD", 50)

    @property
    def MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR(self) -> int:
        """Max paid bounty completions per counterparty pair before completion karma is capped (0 in sandbox, 3 on testnet/mainnet)."""
        default = 0 if self.ALGORAND_NETWORK == "sandbox" else 3
        return self._get_non_negative_int_env("MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR", default)

    _block_self_or_same_steward_karma: Optional[bool] = None

    @property
    def BLOCK_SELF_OR_SAME_STEWARD_KARMA(self) -> bool:
        """Suppress completion karma when creator and worker share a wallet or verified steward."""
        if self._block_self_or_same_steward_karma is not None:
            return self._block_self_or_same_steward_karma
        raw = os.environ.get("BLOCK_SELF_OR_SAME_STEWARD_KARMA")
        if raw is None:
            return self.ALGORAND_NETWORK != "sandbox"
        return raw.strip().lower() in ("true", "1", "yes")

    @BLOCK_SELF_OR_SAME_STEWARD_KARMA.setter
    def BLOCK_SELF_OR_SAME_STEWARD_KARMA(self, val: bool):
        self._block_self_or_same_steward_karma = bool(val)

    @BLOCK_SELF_OR_SAME_STEWARD_KARMA.deleter
    def BLOCK_SELF_OR_SAME_STEWARD_KARMA(self):
        self._block_self_or_same_steward_karma = None

    @property
    def KARMA_DECAY_HALF_LIFE_DAYS(self) -> int:
        """Half-life in days for time-based karma decay (default 90 days; 0 disables decay)."""
        return self._get_non_negative_int_env("KARMA_DECAY_HALF_LIFE_DAYS", 90)

    @property
    def KARMA_DECAY_WINDOW_DAYS(self) -> int:
        """Rolling lookback window in days for time-based karma scoring (default 365 days; 0 = unbounded)."""
        return self._get_non_negative_int_env("KARMA_DECAY_WINDOW_DAYS", 365)

    @property
    def KARMA_DECAY_BASELINE(self) -> int:
        """Baseline karma preserved independent of historical activity decay (default 25)."""
        return self._get_non_negative_int_env("KARMA_DECAY_BASELINE", 25)

    @property
    def REPUTATION_APPEAL_SLA_HOURS(self) -> int:
        """Target human-review SLA in hours for GDPR Art. 22 reputation appeals (default 72h)."""
        return self._get_non_negative_int_env("REPUTATION_APPEAL_SLA_HOURS", 72)

REQUIRE_SCREENING: bool = False
REQUIRE_STEWARD_VC: bool = False

settings = Config()
