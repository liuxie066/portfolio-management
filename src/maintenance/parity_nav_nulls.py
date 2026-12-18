"""Read-only, per-trial evidence for two narrowly defined business parity nulls."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Mapping

from src.app.nav_finality import evaluate_nav_finality
from src.domain.nav_calculator import NavCalculator
from src.domain.nav_history_index import NavHistoryIndex
from src.models import NAVHistory
from src.storage.sqlite.connection import canonical_decimal_text


class ParityNavTrial:
    """Observe the actual formal calculation and model, only on this parity instance."""

    def __init__(self, portfolio: Any):
        self.portfolio = portfolio
        self.records: dict[str, list] = {}
        self.audits: dict[str, list] = {}
        self._restores = []
        self._active = None

    def _replace(self, obj, name, value):
        own = name in vars(obj)
        previous = getattr(obj, name)
        self._restores.append((obj, name, own, previous))
        setattr(obj, name, value)
        return previous

    def __enter__(self):
        portfolio = self.portfolio
        storage = portfolio.storage
        original_audit = storage.audit_nav_history_duplicates
        original_calc = portfolio._calc_nav_metrics
        original_record = portfolio.record_nav

        def audit(account=None, **kwargs):
            result = original_audit(account=account, **kwargs)
            self.audits.setdefault(account, []).append(copy.deepcopy(result))
            return result

        def calc(**kwargs):
            captured = copy.deepcopy(kwargs)
            result = original_calc(**kwargs)
            if self._active is not None:
                self._active["calculations"].append((captured, copy.deepcopy(result)))
            return result

        def record(account, *args, **kwargs):
            entry = {
                "account": account,
                "arguments": copy.copy(kwargs),
                "calculations": [],
            }
            previous = self._active
            self._active = entry
            try:
                model = original_record(account, *args, **kwargs)
                entry["model"] = copy.deepcopy(model)
                return model
            finally:
                self.records.setdefault(account, []).append(entry)
                self._active = previous

        self._replace(storage, "audit_nav_history_duplicates", audit)
        self._replace(portfolio, "_calc_nav_metrics", calc)
        self._replace(portfolio, "record_nav", record)
        return self

    def __exit__(self, *_exc):
        for obj, name, own, previous in reversed(self._restores):
            if own:
                setattr(obj, name, previous)
            else:
                delattr(obj, name)


def _day(value):
    return value if type(value) is date else date.fromisoformat(str(value))


def _project(nav):
    if not isinstance(nav, NAVHistory):
        raise ValueError("actual history/model is not NAVHistory")
    payload = nav.model_dump(mode="json", exclude={"record_id"})
    for field in NAVHistory.model_fields:
        if field not in {"record_id", "date", "account", "details"}:
            value = NavCalculator._nav_field_decimal(nav, field)
            payload[field] = (
                canonical_decimal_text(value) if value is not None else None
            )
    return payload


def _valid_reference(nav, account):
    projected = _project(nav)
    if (
        nav.account != account
        or not evaluate_nav_finality(nav.details, target_date=nav.date).eligible
    ):
        raise ValueError("selected latest baseline is not a matching valid final row")
    for field in ("nav", "shares", "total_value"):
        value = Decimal(projected[field])
        if value < 0 or (field != "shares" and value == 0):
            raise ValueError("selected baseline violates formal numeric constraints")
    return {
        key: projected[key]
        for key in ("account", "date", "nav", "shares", "total_value")
    }


def _sources(item, field, target):
    """Only same-trial sources; a later nav_snapshot.latest is not this trial."""
    nav = item.get("nav_result")
    if not isinstance(nav, Mapping) or field not in nav:
        raise ValueError(f"nav_result.{field} is missing")
    sources = [nav, item]
    for parent in (item, nav):
        record = parent.get("nav_record")
        if isinstance(record, Mapping):
            sources.append(record)
        elif isinstance(record, NAVHistory):
            sources.append(record.model_dump())
    report = item.get("report")
    if isinstance(report, Mapping):
        if _day(report.get("date")) != target:
            raise ValueError("report date differs from trial")
        sources.append(report)
    latest = (item.get("nav_snapshot") or {}).get("latest")
    if (
        isinstance(latest, Mapping)
        and latest.get("date")
        and _day(latest["date"]) == target
    ):
        sources.append(latest)
    values = [source[field] for source in sources if field in source]
    canonical = [
        None if value is None else canonical_decimal_text(value, field_name=field)
        for value in values
    ]
    if any(value != canonical[0] for value in canonical):
        raise ValueError(f"contradictory {field} sources")
    return canonical[0]


def _trial(raw, trial, account, target):
    if (
        raw.get("success") is not True
        or raw.get("status") != "completed"
        or raw.get("dry_run") is not True
        or (raw.get("calendar") or {}).get("business_day") is not True
        or _day(raw.get("date")) != target
    ):
        raise ValueError("group did not complete the target dry-run")
    items = [item for item in raw.get("items", []) if item.get("account") == account]
    if len(items) != 1:
        raise ValueError("trial account is missing or duplicated")
    item = items[0]
    nav = item.get("nav_result") or {}
    if (
        item.get("success") is not True
        or item.get("status") != "dry_run"
        or _day(item.get("date")) != target
        or nav.get("success") is not True
        or nav.get("status") != "dry_run"
        or nav.get("dry_run") is not True
        or _day(nav.get("date")) != target
    ):
        raise ValueError("account did not genuinely complete target dry-run")
    records = trial.records.get(account, [])
    if len(records) != 1:
        raise ValueError("actual formal trial evidence is missing or ambiguous")
    record = records[0]
    model = record.get("model")
    if (
        not isinstance(model, NAVHistory)
        or model.account != account
        or model.date != target
        or record["arguments"].get("dry_run") is not True
        or record["arguments"].get("persist") is not True
        or record["arguments"].get("nav_date") != target
    ):
        raise ValueError("actual NAV model or calculation scope mismatch")
    if len(record["calculations"]) != 1:
        raise ValueError("actual formal calculation evidence is missing or ambiguous")
    inputs, output = record["calculations"][0]
    if inputs.get("account") != account or inputs.get("today") != target:
        raise ValueError("actual calculation scope mismatch")
    exact = output.get("exact_decimals")
    if not isinstance(exact, Mapping):
        raise ValueError("actual formal exact_decimals evidence is missing")
    has_null = False
    for field, calculated in (
        ("pnl", "daily_appreciation"),
        ("ytd_pnl", "year_appreciation"),
    ):
        if field not in exact or calculated not in output:
            raise ValueError(f"actual formal {field} evidence is missing")
        values = [
            exact[field],
            output[calculated],
            getattr(model, field),
            _sources(item, field, target),
        ]
        if any((value is None) != (values[0] is None) for value in values):
            raise ValueError(f"{field} null state differs from actual formal calculation")
        for value in values:
            if value is not None:
                canonical_decimal_text(value, field_name=field)
        has_null = has_null or values[0] is None
    # Genuine numeric results retain the existing strict comparison/history rules.
    # Check formal output first: a common model conversion must not hide its nulls.
    if not has_null:
        return None
    history = inputs.get("all_navs")
    audits = trial.audits.get(account, [])
    if (
        not isinstance(history, list)
        or not audits
        or any(
            a.get("success") is not True
            or a.get("account") != account
            or type(a.get("record_count")) is not int
            or a["record_count"] != len(history)
            or a.get("duplicate_group_count") != 0
            for a in audits
        )
    ):
        raise ValueError(
            "actual history completeness is not certified by full account audit"
        )
    if any(row.account != account for row in history) or len(
        {row.date for row in history}
    ) != len(history):
        raise ValueError("history account/date is not unique")
    projection = sorted((_project(row) for row in history), key=lambda row: row["date"])
    index = NavHistoryIndex.build(history)
    latest = NavHistoryIndex.find_latest_before(history, target, nav_index=index)
    if latest is None:
        raise ValueError("no latest historical baseline")
    baseline = _valid_reference(latest, account)
    if any(
        _project(inputs.get(key)) != _project(latest)
        for key in ("last_nav", "yesterday_nav")
    ):
        raise ValueError("formal calculation used a different latest baseline")
    bases = NavHistoryIndex.period_bases(
        history, target, inputs["start_year"], nav_index=index
    )
    year_end = NavHistoryIndex.find_year_end(
        history, str(target.year - 1), nav_index=index
    )
    if (None if year_end is None else _project(year_end)) != (
        None
        if inputs.get("prev_year_end_nav") is None
        else _project(inputs["prev_year_end_nav"])
    ) or bases["prev_year_end_nav"] is not year_end:
        raise ValueError("formal annual baseline differs from complete history")
    for details in (nav.get("details"), model.details):
        basis = (details or {}).get("cash_flow_basis") or {}
        if basis.get("previous_nav_date") != latest.date.isoformat():
            raise ValueError("cash-flow basis differs from actual historical baseline")
        for public, internal in (
            ("daily_cash_flow", "daily_cash_flow"),
            ("gap_cash_flow", "gap_cash_flow"),
        ):
            if canonical_decimal_text(basis.get(public)) != canonical_decimal_text(
                NavCalculator.quantize_money(inputs[internal])
            ):
                raise ValueError("cash-flow basis differs from calculation")
    return item, model, inputs, output, history, baseline, projection


def assess_nav_nulls(backends, accounts, target, calendar):
    """Return per-field permissions; never repair or replace a trial metric."""
    target = _day(target)
    allowed = {account: set() for account in accounts}
    accepted, refused = [], []
    for account in accounts:
        try:
            for name in ("feishu", "sqlite"):
                raw = backends[name]["raw_b"]
                actual = [item.get("account") for item in raw.get("items", [])]
                if (
                    len(actual) != len(accounts)
                    or set(actual) != set(accounts)
                    or set(raw.get("accounts", [])) != set(accounts)
                ):
                    raise ValueError(
                        "trial account coverage differs from requested scope"
                    )
            sides = [
                _trial(
                    backends[name]["raw_b"], backends[name]["trial"], account, target
                )
                for name in ("feishu", "sqlite")
            ]
            if all(side is None for side in sides):
                continue
            if any(side is None for side in sides):
                raise ValueError("actual model null state differs between backends")
            if sides[0][6] != sides[1][6]:
                raise ValueError("complete histories differ between backends")
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
            refused.append(
                {"account": account, "reason": str(exc), "field": "trial_evidence"}
            )
            continue
        for field in ("pnl", "ytd_pnl"):
            try:
                values = [_sources(side[0], field, target) for side in sides]
                inputs, output, history, baseline = sides[0][2:6]
                if field == "pnl":
                    expected_null = (target - _day(baseline["date"])).days > 1
                else:
                    expected_null = not any(
                        row.date.year == target.year - 1 for row in history
                    )
                if not expected_null:
                    if any(value is None for value in values):
                        raise ValueError(
                            "explicit null has no permitted historical cause"
                        )
                    continue
                if any(value is not None for value in values):
                    raise ValueError(
                        "formal historical rule requires null, not a fabricated number"
                    )
                if any(getattr(side[1], field) is not None for side in sides):
                    raise ValueError(
                        "actual NAV model does not explicitly contain null"
                    )
                annotation = {
                    "account": account,
                    "target_date": target.isoformat(),
                    "baseline_date": baseline["date"],
                    "baseline": baseline,
                    "field": field,
                    "value": None,
                    "daily_cash_flow": canonical_decimal_text(
                        NavCalculator.quantize_money(inputs["daily_cash_flow"])
                    ),
                    "gap_cash_flow": canonical_decimal_text(
                        NavCalculator.quantize_money(inputs["gap_cash_flow"])
                    ),
                    "history_count": len(history),
                    "history_digest": hashlib.sha256(
                        json.dumps(sides[0][6], sort_keys=True).encode()
                    ).hexdigest(),
                }
                if field == "pnl":
                    if any(
                        side[3].get("daily_appreciation", "missing") is not None
                        for side in sides
                    ):
                        raise ValueError(
                            "formal daily calculation did not produce explicit null"
                        )
                    missing, closed = [], []
                    day = _day(baseline["date"]) + timedelta(days=1)
                    while day < target:
                        explanation = calendar.explain(day)
                        state = explanation.get("business_day")
                        if type(state) is not bool:
                            raise ValueError(
                                "intermediate calendar decision is unavailable"
                            )
                        if state:
                            missing.append(day.isoformat())
                        elif explanation.get("reason") in {
                            "weekend",
                            "holiday",
                            "all_markets_closed",
                        }:
                            closed.append(day.isoformat())
                        else:
                            raise ValueError(
                                "intermediate closed-day evidence is unavailable"
                            )
                        day += timedelta(days=1)
                    annotation.update(
                        reason="history_gap" if missing else "normal_market_closure",
                        missing_business_dates=missing,
                        closed_dates=closed,
                    )
                else:
                    if any(
                        side[3].get("year_appreciation", "missing") is not None
                        or NavCalculator.calc_ytd_pnl_decimal(
                            side[2]["total_value"],
                            side[2]["prev_year_end_nav"],
                            side[2]["yearly_cash_flow"],
                        )
                        is not None
                        for side in sides
                    ):
                        raise ValueError(
                            "formal annual rule did not produce explicit null"
                        )
                    annotation.update(
                        reason="missing_previous_calendar_year",
                        annual_baseline=None,
                        missing_baseline_year=target.year - 1,
                        period_start=f"{target.year}-01-01",
                        period_end=target.isoformat(),
                    )
                allowed[account].add(field)
                accepted.append(annotation)
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
            ) as exc:
                refused.append({"account": account, "field": field, "reason": str(exc)})
    return allowed, accepted, refused
