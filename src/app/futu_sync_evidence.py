from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
import json
import os
from pathlib import Path
from typing import Any, Mapping

from src import config
from src.domain.holding_values import canonical_holding_number
from src.domain.snapshot_contracts import digest_payload, exact_holding_quantity, exact_holding_avg_cost, finite_decimal
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir
from src.time_utils import TZ_SHANGHAI, bj_today


FUTU_ASSET_DATASETS = ("pm.pending_asset", "pm.total_assets")
FUTU_HOLDINGS_DIGEST_VERSION = "pm.futu_holdings_digest.v3"


def futu_holdings_digest(holdings) -> str:
    return _futu_holdings_digest(holdings, include_cost=True)


def futu_holdings_digest_legacy_v2(holdings) -> str:
    """Historical exact-quantity digest; does not prove costs."""
    return _futu_holdings_digest(holdings, include_cost=False)


def _futu_holdings_digest(holdings, *, include_cost) -> str:
    rows = []
    for holding in holdings:
        if holding.broker != "富途":
            continue
        qty_dec = finite_decimal(exact_holding_quantity(holding), field="quantity")
        if qty_dec == 0:
            continue
        rows.append([
            holding.asset_id,
            holding.asset_type.value,
            canonical_holding_number(qty_dec),
            holding.currency,
            holding.contract_multiplier,
            holding.asset_class.value if holding.asset_class else None,
        ])
        if include_cost:
            cost = exact_holding_avg_cost(holding)
            rows[-1].append(canonical_holding_number(finite_decimal(cost, field='avg_cost')) if cost is not None else None)
    return digest_payload(sorted(rows, key=lambda row: row[0]))


def futu_holdings_digest_legacy_v1(holdings) -> str:
    """Legacy float-based Futu holdings digest for backward-compatible verification of float-exact rows."""
    rows = [
        [holding.asset_id, holding.asset_type.value, holding.quantity, holding.currency,
         holding.contract_multiplier, holding.asset_class.value if holding.asset_class else None]
        for holding in holdings
        if holding.broker == "富途" and holding.quantity != 0
    ]
    return digest_payload(sorted(rows, key=lambda row: row[0]))


def _has_float_lossy_futu_quantity(holdings) -> bool:
    for holding in holdings:
        if holding.broker != "富途":
            continue
        qty_dec = finite_decimal(exact_holding_quantity(holding), field="quantity")
        if qty_dec == 0:
            continue
        try:
            projected = Decimal(str(float(qty_dec)))
        except (OverflowError, ValueError):
            return True
        if projected != qty_dec:
            return True
    return False


def futu_holdings_digest_matches(receipt: Mapping[str, Any], holdings, *, require_cost_proof=False) -> bool:
    """Keep historical verification separate from a new v3 exact-cost proof."""
    holdings = list(holdings)
    expected = receipt.get("holdings_digest")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    if not all(ch in "0123456789abcdef" for ch in expected.lower()):
        return False
    version = receipt.get("holdings_digest_version")
    exact_digest = futu_holdings_digest(holdings)
    if version == FUTU_HOLDINGS_DIGEST_VERSION:
        return expected == exact_digest
    if require_cost_proof:
        return False
    legacy_v2 = futu_holdings_digest_legacy_v2(holdings)
    if version == 'pm.futu_holdings_digest.v2':
        return expected == legacy_v2
    if version is not None:
        return False
    if expected == legacy_v2:
        return True
    # Legacy unversioned v1 receipt: only accept when every Futu quantity is float-exact,
    # so high-precision trailing-digit drift can never hide behind float rounding.
    if _has_float_lossy_futu_quantity(holdings):
        return False
    return expected == futu_holdings_digest_legacy_v1(holdings)


class FutuSyncEvidenceStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (config.get_data_dir() / "futu_sync_receipts")

    def save(self, account: str, sync_run_id: str, receipt: dict[str, Any]) -> dict[str, str]:
        account_dir = self.root / account
        history_path = account_dir / "history" / f"{sync_run_id}.json"
        latest_path = account_dir / "latest.json"
        with host_quiesce_shared(data_dir=resolve_quiesce_data_dir(self.root.parent)):
            self._atomic_write(history_path, receipt)
            self._atomic_write(latest_path, receipt)
        return {
            "history_ref": f"futu-sync-receipt:{account}:{sync_run_id}",
            "latest_ref": f"futu-sync-receipt:{account}:latest",
        }

    def latest(self, account: str) -> dict[str, Any] | None:
        path = self.root / account / "latest.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def manages_cash(self, account: str) -> bool:
        profiles = config.get("futu.profiles", {})
        return account in (profiles or {}) or self.cash_write(account) is not None

    def save_cash_write(self, account: str, payload: dict[str, Any]) -> None:
        with host_quiesce_shared(data_dir=resolve_quiesce_data_dir(self.root.parent)):
            self._atomic_write(self.root / account / "cash_write.json", payload)

    def cash_write(self, account: str) -> dict[str, Any] | None:
        path = self.root / account / "cash_write.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def require_nav_capture(self, account: str, nav_date: date, holdings) -> dict[str, Any]:
        from .business_calendar_service import BusinessCalendarService

        latest = self.latest(account)
        if not latest or not latest.get("success"):
            raise ValueError("formal NAV requires a successful Futu portfolio sync")
        verdicts = (latest.get("reconciliation") or {}).get("datasets") or {}
        if any((verdicts.get(key) or {}).get("status") != "trusted" for key in FUTU_ASSET_DATASETS):
            raise ValueError("formal NAV requires verified Futu pending and total assets")
        cash_write = latest.get("cash_write") or {}
        observed_at = datetime.fromisoformat(cash_write.get("observed_at_utc") or "")
        if observed_at.tzinfo is None:
            raise ValueError("Futu sync observation timestamp is not timezone-aware")
        local = observed_at.astimezone(TZ_SHANGHAI)
        cash_started = datetime.fromisoformat(cash_write.get("cash_read_started_at") or "")
        if cash_started.tzinfo is None:
            raise ValueError("Futu cash read timestamp is not timezone-aware")
        local_start = cash_started.astimezone(TZ_SHANGHAI)
        current_date = bj_today()
        if (
            local.date() != current_date
            or local_start.date() != current_date
            # 09:00 Beijing is before the next regular HK/CN/US open.
            or not time(8, 10) <= local_start.time() <= local.time() < time(9)
            or BusinessCalendarService.from_config().default_nav_date(run_date=current_date) != nav_date
        ):
            raise ValueError("Futu capture is outside the early NAV window; use archived valuation evidence")
        if (
            cash_write.get("status") != "verified"
            or cash_write.get("snapshot_id") != latest.get("source_snapshot_id")
            or not futu_holdings_digest_matches(latest, holdings, require_cost_proof=True)
        ):
            raise ValueError("current Futu holdings do not match verified NAV capture")
        return cash_write

    @staticmethod
    def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
