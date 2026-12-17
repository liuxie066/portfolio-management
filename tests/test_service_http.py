from __future__ import annotations

from unittest.mock import Mock

from fastapi.testclient import TestClient

from src.service import PortfolioService
from src.service.http import app as module_app, create_app


def _client(app, host="127.0.0.1"):
    return TestClient(app, client=(host, 50000))


class FakePortfolioService:
    def __init__(self):
        self.calls = []

    def health(self):
        self.calls.append(("health", {}))
        return {"success": True, "status": "ok"}

    def quality_status(self):
        self.calls.append(("quality_status", {}))
        dataset_ids = (
            "pm.account_mapping",
            "pm.holdings_quantity",
            "pm.cost_basis",
            "pm.cash_aggregate",
            "pm.fund_mmf",
            "pm.prices",
            "pm.fx",
            "pm.nav",
            "pm.nav_history",
        )
        return {
            "schema_version": "investment.quality_status.v1",
            "producer": {
                "service": "portfolio-management",
                "producer_version": "0.1.0",
                "policy_version": "quality-policy-v1",
                "instance_id": "pm-test",
            },
            "observed_at_utc": "2026-07-26T01:00:00Z",
            "runtime": {
                "status": "healthy",
                "as_of_utc": "2026-07-26T01:00:00Z",
                "checks": [],
            },
            "datasets": [
                {
                    "dataset_id": dataset_id,
                    "scope": {"account": "alice"},
                    "status": "trusted",
                    "as_of_utc": "2026-07-26T01:00:00Z",
                    "freshness": {
                        "status": "fresh",
                        "observed_at_utc": "2026-07-26T01:00:00Z",
                    },
                    "reason_codes": [],
                }
                for dataset_id in dataset_ids
            ],
            "incidents": [],
        }

    def list_accounts(self, **kwargs):
        self.calls.append(("list_accounts", kwargs))
        return {"success": True, "accounts": ["alice"], "count": 1}

    def list_nav_accounts(self, **kwargs):
        self.calls.append(("list_nav_accounts", kwargs))
        return {"success": True, "accounts": ["alice"]}

    def multi_account_overview(self, **kwargs):
        self.calls.append(("overview", kwargs))
        accounts = [item for item in (kwargs["accounts"] or "").split(",") if item]
        return {
            "success": True,
            "status": "ok",
            "accounts": accounts,
            "account_count": len(accounts),
            "successful_count": len(accounts),
            "failed_count": 0,
            "summary": {},
            "items": [],
        }

    def get_holdings(self, **kwargs):
        self.calls.append(("holdings", kwargs))
        return {"success": True, "account": kwargs["account"], "holdings": [], "count": 0}

    def get_cash(self, **kwargs):
        self.calls.append(("cash", kwargs))
        return {
            "success": True,
            "account": kwargs["account"],
            "by_currency": {},
            "items": [],
            "count": 0,
        }

    def refresh_futu_holdings(self, **kwargs):
        self.calls.append(("refresh_futu_holdings", kwargs))
        return {"success": True, "status": "written", **kwargs}

    def get_nav(self, **kwargs):
        self.calls.append(("nav", kwargs))
        return {"success": True, "days": kwargs["days"], "latest": {}, "history": []}

    def get_capital_facts(self, **kwargs):
        self.calls.append(("capital_facts", kwargs))
        return {
            "schema_version": "portfolio.capital_facts.v1",
            "success": True,
            "status": "ok",
            "account": kwargs["account"],
            "period": {
                "kind": kwargs["period"],
                "requested_as_of_month": kwargs["as_of_month"],
            },
            "amounts": {"currency": "CNY"},
        }

    def get_valuation_evidence(self, **kwargs):
        self.calls.append(("valuation_evidence", kwargs))
        return {
            "schema_version": "portfolio.valuation_evidence.v1",
            "success": True,
            "status": "complete",
            "scope": kwargs,
            "snapshot": {"observed_at": "2026-07-26T00:00:00Z"},
            "holdings": [],
            "quotes": [],
            "account_status": [],
            "warnings": [],
        }

    def record_nav(self, **kwargs):
        self.calls.append(("record_nav", kwargs))
        return {"success": True, "dry_run": kwargs["dry_run"], "account": kwargs["account"]}

    def get_distribution(self, **kwargs):
        self.calls.append(("distribution", kwargs))
        return {"success": True, "account": kwargs["account"], "total_value": 0, "by_type": []}

    def full_report(self, **kwargs):
        self.calls.append(("full_report", kwargs))
        return {
            "success": True,
            "account": kwargs["account"],
            "generated_at": "2026-07-26T01:00:00",
            "overview": {},
            "nav": None,
            "returns": {},
            "top_holdings": [],
            "distribution": [],
        }

    def generate_report(self, **kwargs):
        self.calls.append(("generate_report", kwargs))
        return {"success": True, "report_type": kwargs["report_type"]}

    def daily_report_bundle(self, **kwargs):
        self.calls.append(("daily_report_bundle", kwargs))
        return {"success": True, "account": kwargs["account"], "dry_run": kwargs["dry_run"]}

    def audit_nav_history_duplicates(self, **kwargs):
        self.calls.append(("audit_nav_history_duplicates", kwargs))
        return {"success": True, "duplicate_group_count": 0}

    def daily_nav_job(self, **kwargs):
        self.calls.append(("daily_nav_job", kwargs))
        return {"success": True, "status": "completed", "dry_run": kwargs["dry_run"]}


def test_module_app_rejects_remote_clients_by_default():
    response = _client(module_app, "203.0.113.5").get(
        "/health",
        headers={"host": "127.0.0.1", "x-forwarded-for": "127.0.0.1"},
    )

    assert response.status_code == 403
    assert "loopback clients only" in response.json()["detail"]


def test_http_service_allows_only_actual_loopback_clients():
    service = FakePortfolioService()
    app = create_app(service=service)

    assert _client(app, "127.0.0.1").get("/health").status_code == 200
    assert _client(app, "::1").get("/health").status_code == 200

    response = _client(app, "203.0.113.5").get(
        "/health",
        headers={"host": "localhost", "x-forwarded-for": "127.0.0.1"},
    )
    assert response.status_code == 403
    assert service.calls == [("health", {}), ("health", {})]


def test_http_service_explicit_remote_override_and_env(monkeypatch):
    service = FakePortfolioService()
    resp_flag = _client(create_app(service=service, allow_remote=True), "203.0.113.5").get("/health")
    assert resp_flag.status_code == 403
    assert resp_flag.json()["error_code"] == "LOOPBACK_ONLY_ROUTE"

    monkeypatch.setenv("PORTFOLIO_SERVICE_ALLOW_REMOTE", "true")
    resp_env = _client(create_app(service=service), "203.0.113.5").get("/health")
    assert resp_env.status_code == 403
    assert resp_env.json()["error_code"] == "LOOPBACK_ONLY_ROUTE"


def test_http_service_routes_delegate_to_portfolio_service():
    service = FakePortfolioService()
    client = _client(create_app(service=service))

    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/accounts", params={"include_default": False}).json()["accounts"] == ["alice"]
    assert client.get("/accounts/nav", params={"include_default": True}).json()["accounts"] == ["alice"]
    assert client.get("/accounts/overview", params={"accounts": "alice,bob", "price_timeout": 7}).json()["accounts"] == ["alice", "bob"]
    assert client.get("/holdings", params={"account": "alice/bob", "include_cash": False, "group_by_market": True, "include_price": True}).json()["account"] == "alice/bob"
    assert client.get("/cash", params={"account": "alice/bob"}).json()["account"] == "alice/bob"
    assert client.get("/nav", params={"account": "alice/bob", "days": 14}).json()["days"] == 14
    assert client.get("/analysis/capital-facts", params={"account": "alice/bob", "period": "mtd", "as_of_month": "2026-06"}).json()["status"] == "ok"
    evidence = client.post(
        "/analysis/valuation-evidence",
        json={"accounts": ["alice"], "supplemental_codes": ["NVDA"], "price_timeout": 13},
    ).json()
    assert evidence["status"] == "complete"
    assert client.post("/nav/record", json={"account": "alice/bob", "price_timeout": 8, "dry_run": False, "confirm": True, "overwrite_existing": False, "run_id": "run-nav-1"}).json()["dry_run"] is False
    assert client.get("/nav/duplicates", params={"account": "alice/bob"}).json()["duplicate_group_count"] == 0
    assert client.get("/distribution", params={"account": "alice/bob"}).json()["account"] == "alice/bob"
    assert client.get("/report/full", params={"account": "alice/bob", "price_timeout": 9}).json()["account"] == "alice/bob"
    assert client.post("/report/daily-bundle", json={"account": "alice/bob", "price_timeout": 10, "dry_run": False, "confirm": True, "use_bulk_persist": True, "sync_futu_cash_mmf": True, "sync_futu_dry_run": False, "run_id": "run-report-1"}).json()["dry_run"] is False
    assert client.post("/daily-nav-job", json={"accounts": ["alice", "bob"], "nav_date": "2026-05-22", "price_timeout": 12, "dry_run": True, "overwrite_existing": False}).json()["status"] == "completed"
    replay_ref = "nav-valuation-evidence:v1:alice:2026-05-22:" + "1" * 64
    assert client.post("/daily-nav-job", json={"account": "alice", "nav_date": "2026-05-22", "valuation_ref": replay_ref}).json()["status"] == "completed"
    assert client.get("/report/monthly", params={"account": "alice/bob", "price_timeout": 11}).json()["report_type"] == "monthly"

    assert service.calls == [
        ("health", {}),
        ("list_accounts", {"include_default": False}),
        ("list_nav_accounts", {"include_default": True}),
        ("overview", {"accounts": "alice,bob", "price_timeout": 7, "include_details": False}),
        ("holdings", {"account": "alice/bob", "include_cash": False, "group_by_market": True, "include_price": True}),
        ("cash", {"account": "alice/bob"}),
        ("nav", {"account": "alice/bob", "days": 14}),
        ("capital_facts", {"account": "alice/bob", "period": "mtd", "as_of_month": "2026-06"}),
        (
            "valuation_evidence",
            {"accounts": ["alice"], "supplemental_codes": ["NVDA"], "price_timeout": 13},
        ),
        ("record_nav", {"account": "alice/bob", "price_timeout": 8, "dry_run": False, "confirm": True, "overwrite_existing": False, "use_bulk_persist": False, "run_id": "run-nav-1"}),
        ("audit_nav_history_duplicates", {"account": "alice/bob"}),
        ("distribution", {"account": "alice/bob", "accounts": None, "by_asset": False, "include_value": True}),
        ("full_report", {"account": "alice/bob", "price_timeout": 9}),
        ("daily_report_bundle", {"account": "alice/bob", "price_timeout": 10, "dry_run": False, "confirm": True, "overwrite_existing": False, "use_bulk_persist": True, "sync_futu_cash_mmf": True, "sync_futu_dry_run": False, "run_id": "run-report-1"}),
        ("daily_nav_job", {"accounts": ["alice", "bob"], "nav_date": "2026-05-22", "price_timeout": 12, "dry_run": True, "confirm": False, "overwrite_existing": False, "use_bulk_persist": False, "sync_futu_cash_mmf": False, "force_non_business_day": False}),
        ("daily_nav_job", {"account": "alice", "nav_date": "2026-05-22", "price_timeout": 30, "dry_run": True, "confirm": False, "overwrite_existing": False, "use_bulk_persist": False, "sync_futu_cash_mmf": False, "force_non_business_day": False, "valuation_ref": replay_ref}),
        ("generate_report", {"account": "alice/bob", "report_type": "monthly", "price_timeout": 11}),
    ]


def test_quality_status_is_independently_authenticated_no_store_and_etag(monkeypatch):
    monkeypatch.setenv("PM_QUALITY_READ_TOKEN", "pm-read-secret")
    service = FakePortfolioService()
    client = _client(create_app(service=service))

    unauthorized = client.get("/quality/status")
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["code"] == "QUALITY_AUTH_FAILED"
    assert unauthorized.headers["cache-control"] == "no-store"
    assert service.calls == []

    response = client.get(
        "/quality/status",
        headers={"Authorization": "Bearer pm-read-secret"},
    )
    assert response.status_code == 200
    assert response.json()["schema_version"] == "investment.quality_status.v1"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-quality-schema-version"] == "investment.quality_status.v1"
    assert response.headers["etag"].startswith('"sha256:')

    unchanged = client.get(
        "/quality/status",
        headers={
            "Authorization": "Bearer pm-read-secret",
            "If-None-Match": response.headers["etag"],
        },
    )
    assert unchanged.status_code == 304
    assert service.calls == [("quality_status", {}), ("quality_status", {})]


def test_quality_status_missing_artifact_is_safe_503(monkeypatch):
    monkeypatch.setenv("PM_QUALITY_READ_TOKEN", "pm-read-secret")
    service = FakePortfolioService()
    service.quality_status = lambda: None

    response = _client(create_app(service=service)).get(
        "/quality/status",
        headers={"Authorization": "Bearer pm-read-secret"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "QUALITY_STATUS_UNAVAILABLE"
    assert "path" not in response.text.lower()


def test_quality_status_keychain_lookup_failure_is_redacted_503(monkeypatch):
    from src import config

    def unavailable(key, default=None):
        if key == "quality.read_token":
            raise config.FeishuCredentialConfigError("keychain_unavailable", key)
        return default

    monkeypatch.setattr(config, "get", unavailable)
    service = FakePortfolioService()

    response = _client(create_app(service=service)).get("/quality/status")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "QUALITY_AUTH_UNAVAILABLE"
    assert response.headers["cache-control"] == "no-store"
    assert "keychain" not in response.text.lower()
    assert service.calls == []


def test_http_capital_facts_validates_period_and_month():
    client = _client(create_app(service=FakePortfolioService()))

    assert client.get(
        "/analysis/capital-facts",
        params={"account": "alice", "period": "weekly", "as_of_month": "2026-06"},
    ).status_code == 422
    assert client.get(
        "/analysis/capital-facts",
        params={"account": "alice", "period": "mtd", "as_of_month": "2026-6"},
    ).status_code == 422
    assert client.get(
        "/analysis/capital-facts",
        params={"account": "alice", "period": "mtd"},
    ).status_code == 422

def test_http_service_rejects_unknown_report_type():
    response = _client(create_app(service=FakePortfolioService())).get(
        "/report/weekly", params={"account": "alice"}
    )

    assert response.status_code == 400
    assert "unsupported report_type=weekly" in response.json()["detail"]


def test_http_futu_holdings_sync_routes_delegate_to_service():
    class FutuService(FakePortfolioService):
        def sync_futu_holdings(self, **kwargs):
            self.calls.append(("sync_futu_holdings", kwargs))
            return {
                "success": True,
                "status": "written",
                "broker": "富途",
                "source": "futu-openapi",
                "source_snapshot_id": "snapshot-1",
                "sync_run_id": "sync-1",
                "stages": {},
                "positions": [],
                **kwargs,
            }

    service = FutuService()
    client = _client(create_app(service=service))

    query = client.post("/futu/holdings/sync", json={
        "account": "lx",
        "dry_run": False,
        "confirm": True,
        "allow_empty_stock_snapshot": True,
    }).json()
    assert query["account"] == "lx"
    versioned = client.post("/api/v1/futu/holdings/sync", json={
        "account": "lx",
        "dry_run": False,
        "confirm": True,
        "allow_empty_stock_snapshot": True,
    })
    assert versioned.json()["account"] == "lx"
    assert versioned.headers["x-pm-api-version"] == "portfolio.api.v1"
    assert service.calls == [
        ("sync_futu_holdings", {
            "account": "lx",
            "dry_run": False,
            "confirm": True,
            "allow_empty_stock_snapshot": True,
        }),
        ("sync_futu_holdings", {
            "account": "lx",
            "dry_run": False,
            "confirm": True,
            "allow_empty_stock_snapshot": True,
        }),
    ]


def test_http_futu_holdings_refresh_accepts_and_runs_background_task_once():
    service = FakePortfolioService()
    response = _client(create_app(service=service)).post(
        "/api/v1/futu/holdings/refresh-requests",
        json={"account": "lx", "request_id": "stock-refresh:abc_123"},
    )

    assert response.status_code == 202
    assert response.json() == {
        "success": True,
        "status": "accepted",
        "account": "lx",
        "request_id": "stock-refresh:abc_123",
    }
    assert response.headers["x-pm-api-version"] == "portfolio.api.v1"
    assert service.calls == [
        (
            "refresh_futu_holdings",
            {"account": "lx", "request_id": "stock-refresh:abc_123"},
        )
    ]


def test_http_futu_holdings_refresh_rejects_invalid_or_extra_input():
    service = FakePortfolioService()
    client = _client(create_app(service=service))

    for payload in (
        {"account": "LX", "request_id": "stock-refresh:abc"},
        {"account": "lx", "request_id": "stock/refresh/abc"},
        {"account": "lx", "request_id": "stock-refresh:abc", "quantity": 100},
    ):
        response = client.post(
            "/api/v1/futu/holdings/refresh-requests",
            json=payload,
        )
        assert response.status_code == 422
        assert response.headers["x-pm-api-version"] == "portfolio.api.v1"
        assert response.json()["error_code"] == "INPUT_VALIDATION_ERROR"

    assert service.calls == []


def test_http_futu_holdings_refresh_remains_accepted_when_background_sync_fails(
    caplog,
):
    service = PortfolioService(storage=object(), futu_receipt_service=Mock())
    service._run_futu_holdings_sync = Mock(side_effect=RuntimeError("sync failed"))
    response = _client(create_app(service=service)).post(
        "/api/v1/futu/holdings/refresh-requests",
        json={"account": "lx", "request_id": "stock-refresh:failed"},
    )

    assert response.status_code == 202
    assert response.json()["status"] == "accepted"
    service._futu_receipt_service.send.assert_not_called()
    assert "pm_futu_refresh_failed account=lx request_id=stock-refresh:failed" in caplog.text


def test_http_futu_holdings_refresh_rejects_remote_clients():
    service = FakePortfolioService()
    response = _client(create_app(service=service), "203.0.113.5").post(
        "/api/v1/futu/holdings/refresh-requests",
        json={"account": "lx", "request_id": "stock-refresh:abc"},
    )

    assert response.status_code == 403
    assert service.calls == []


def test_om_facing_v1_routes_match_legacy_and_expose_version_headers():
    service = FakePortfolioService()
    client = _client(create_app(service=service))
    cases = [
        ("get", "/accounts", {"include_default": False}, None),
        ("get", "/accounts/overview", {"accounts": "alice", "price_timeout": 7}, None),
        ("get", "/holdings", {"account": "alice"}, None),
        ("get", "/cash", {"account": "alice"}, None),
        ("get", "/nav", {"account": "alice"}, None),
        (
            "get",
            "/analysis/capital-facts",
            {"account": "alice", "period": "mtd", "as_of_month": "2026-07"},
            None,
        ),
        ("get", "/distribution", {"account": "alice"}, None),
        ("get", "/report/full", {"account": "alice"}, None),
        (
            "post",
            "/analysis/valuation-evidence",
            None,
            {"accounts": ["alice"], "supplemental_codes": [], "price_timeout": 5},
        ),
    ]

    for method, legacy_path, params, payload in cases:
        legacy = client.request(method, legacy_path, params=params, json=payload)
        versioned = client.request(method, f"/api/v1{legacy_path}", params=params, json=payload)
        assert versioned.status_code == legacy.status_code == 200
        versioned_payload = versioned.json()
        assert versioned_payload.pop("freshness")["status"] == "fresh"
        assert versioned_payload.pop("retrieved_at_utc").endswith("Z")
        legacy_payload = {key: value for key, value in legacy.json().items() if value is not None}
        if legacy_path == "/report/full":
            assert isinstance(legacy_payload["distribution"], list)
            assert versioned_payload.pop("distribution") == {"by_type": legacy_payload.pop("distribution")}
        assert versioned_payload == legacy_payload
        assert versioned.headers["x-pm-api-version"] == "portfolio.api.v1"
        assert legacy.headers["deprecation"] == "true"
        assert legacy.headers["link"] == f'</api/v1{legacy_path}>; rel="successor-version"'


def test_v1_errors_are_stable_and_legacy_payload_is_unchanged():
    service = FakePortfolioService()
    service.get_holdings = lambda **_: {"success": False, "error": "broker unavailable"}
    client = _client(create_app(service=service))

    legacy = client.get("/holdings", params={"account": "alice"})
    assert legacy.status_code == 200
    assert legacy.json() == {"success": False, "error": "broker unavailable"}

    versioned = client.get("/api/v1/holdings", params={"account": "alice"})
    assert versioned.status_code == 503
    assert versioned.json()["error_code"] == "PM_SERVICE_UNAVAILABLE"
    assert versioned.json()["message"] == "broker unavailable"
    assert versioned.json()["request_id"].startswith("req-")
    assert versioned.headers["x-pm-api-version"] == "portfolio.api.v1"

    invalid = client.get("/api/v1/holdings")
    assert invalid.status_code == 422
    assert invalid.json()["error_code"] == "INPUT_VALIDATION_ERROR"


def test_v1_freshness_is_unavailable_when_owner_evidence_is_missing():
    service = FakePortfolioService()
    service.quality_status = lambda: {
        "schema_version": "investment.quality_status.v1",
        "datasets": [],
    }

    payload = _client(create_app(service=service)).get(
        "/api/v1/cash",
        params={"account": "alice"},
    ).json()

    assert payload["freshness"] == {
        "status": "unavailable",
        "trust_status": "unavailable",
        "dataset_ids": ["pm.cash_aggregate", "pm.fund_mmf"],
        "reason_codes": ["DATASET_EVIDENCE_MISSING"],
    }


def test_v1_freshness_propagates_stale_partial_owner_evidence():
    service = FakePortfolioService()
    artifact = service.quality_status()
    for dataset in artifact["datasets"]:
        if dataset["dataset_id"] == "pm.fund_mmf":
            dataset["status"] = "partial"
            dataset["freshness"]["status"] = "stale"
            dataset["reason_codes"] = ["SOURCE_STALE"]
    service.quality_status = lambda: artifact

    payload = _client(create_app(service=service)).get(
        "/api/v1/cash",
        params={"account": "alice"},
    ).json()

    assert payload["freshness"]["status"] == "stale"
    assert payload["freshness"]["trust_status"] == "partial"
    assert payload["freshness"]["reason_codes"] == ["SOURCE_STALE"]


def test_v1_non_futu_valuation_preserves_scoped_freshness():
    service = FakePortfolioService()
    service.quality_status = lambda: {"datasets": []}
    scoped = FakePortfolioService.get_valuation_evidence

    def get_valuation_evidence(**kwargs):
        result = scoped(service, **kwargs)
        result["scope"]["holdings_scope"] = "non_futu"
        result["freshness"] = {
            "status": "fresh", "trust_status": "trusted",
            "observed_at_utc": "2026-07-26T00:00:00Z",
            "dataset_ids": ["pm.holdings_feishu"], "reason_codes": [],
        }
        result["retrieved_at_utc"] = "2026-07-26T00:00:01Z"
        result["quality_issues"] = [{"account": "alice", "broker": "IBKR", "code": "BANK", "reason_code": "INCLUDED_FX_MISSING"}]
        return result

    service.get_valuation_evidence = get_valuation_evidence
    response = _client(create_app(service=service)).post(
        "/api/v1/analysis/valuation-evidence",
        json={"accounts": ["alice"], "holdings_scope": "non_futu"},
    )

    assert response.status_code == 200
    assert response.json()["freshness"]["dataset_ids"] == ["pm.holdings_feishu"]
    assert response.json()["freshness"]["trust_status"] == "trusted"
    assert response.json()["quality_issues"][0]["reason_code"] == "INCLUDED_FX_MISSING"
    assert service.calls == [("valuation_evidence", {
        "accounts": ["alice"], "supplemental_codes": [], "price_timeout": 30,
        "holdings_scope": "non_futu",
    })]


def test_openapi_contract_contains_only_real_om_v1_capabilities():
    schema = create_app(service=FakePortfolioService()).openapi()
    required = {
        "/api/v1/accounts",
        "/api/v1/accounts/overview",
        "/api/v1/holdings",
        "/api/v1/cash",
        "/api/v1/nav",
        "/api/v1/analysis/capital-facts",
        "/api/v1/analysis/valuation-evidence",
        "/api/v1/distribution",
        "/api/v1/report/full",
        "/api/v1/futu/holdings/sync",
    }
    assert required <= set(schema["paths"])
    assert "/api/v1/analysis/cash-facts" not in schema["paths"]
    for path in required:
        operation = next(iter(schema["paths"][path].values()))
        header = operation["responses"]["200"]["headers"]["X-PM-API-Version"]
        assert header["schema"]["const"] == "portfolio.api.v1"
        for status, response in operation["responses"].items():
            if status != "200":
                assert response["headers"]["X-PM-API-Version"] == header
    accounts_schema = schema["components"]["schemas"]["AccountsResponse"]
    assert {"success", "accounts", "count", "freshness", "retrieved_at_utc"} <= set(accounts_schema["required"])
    holdings_schema = schema["components"]["schemas"]["HoldingsResponse"]
    assert {"success", "count", "freshness", "retrieved_at_utc"} <= set(holdings_schema["required"])
    full_report_schema = schema["components"]["schemas"]["FullReportResponse"]
    assert {"success", "generated_at", "overview", "returns", "top_holdings", "distribution", "freshness", "retrieved_at_utc"} <= set(
        full_report_schema["required"]
    )
    assert full_report_schema["properties"]["distribution"]["type"] == "object"


def test_full_report_response_model_requires_object_distribution():
    import pytest
    from pydantic import ValidationError
    from src.service.http import FullReportResponse

    base = {
        "success": True,
        "freshness": {
            "status": "fresh",
            "trust_status": "trusted",
            "observed_at_utc": "2026-07-26T01:00:00Z",
            "dataset_ids": ["pm.holdings_quantity"],
            "reason_codes": [],
        },
        "retrieved_at_utc": "2026-07-26T01:00:01Z",
        "generated_at": "2026-07-26T09:00:00",
        "overview": {"total_value": 100.0},
        "returns": {},
        "top_holdings": [],
    }
    valid_empty = FullReportResponse(**base, distribution={"by_type": []})
    assert valid_empty.distribution == {"by_type": []}
    valid_items = FullReportResponse(
        **base,
        distribution={"by_type": [{"type": "stock", "value": 100.0, "ratio": 1.0}]},
    )
    assert valid_items.distribution == {"by_type": [{"type": "stock", "value": 100.0, "ratio": 1.0}]}
    with pytest.raises(ValidationError):
        FullReportResponse(**base, distribution=[])


def test_v1_full_report_real_service_path_multi_currency_and_empty_account(tmp_path, monkeypatch):
    from src.app.operation_state_store import OperationStateStore
    from src.models import AssetClass, AssetType, Holding
    from src.portfolio import PortfolioManager
    from src.storage.sqlite.storage import SqliteStorage

    class _OfflinePriceFetcher:
        _PRICES = {
            "600519": {"price": 1500.0, "cny_price": 1500.0, "currency": "CNY", "exchange_rate": 1.0},
            "AAPL": {"price": 200.0, "cny_price": 1440.0, "currency": "USD", "exchange_rate": 7.2},
            "00700": {"price": 400.0, "cny_price": 368.0, "currency": "HKD", "exchange_rate": 0.92},
            "510300": {"price": 4.0, "cny_price": 4.0, "currency": "CNY", "exchange_rate": 1.0},
            "USD-CASH": {"price": 1.0, "cny_price": 7.2, "currency": "USD", "exchange_rate": 7.2},
            "CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "exchange_rate": 1.0},
        }
        _FX = {"USDCNY": 7.2, "HKDCNY": 0.92}
        _CUR_FX = {"CNY": 1.0, "USD": 7.2, "HKD": 0.92}

        def fetch(self, code: str, **_kwargs):
            row = self._PRICES.get(code)
            return dict(row) if row is not None else None

        def fetch_batch(self, codes, **_kwargs):
            return {c: dict(self._PRICES[c]) for c in codes if c in self._PRICES}

        def get_exchange_rate(self, currency: str) -> float:
            return self._CUR_FX[currency]

        def get_exchange_rates_with_status(self):
            return dict(self._FX), {"status": "ok"}

        def get_cny_price(self, code: str, price: float, currency: str) -> float:
            return price * self._CUR_FX[currency]

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    sqlite_storage = SqliteStorage(
        db_path=tmp_path / "report_full.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    for holding in (
        Holding(
            asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK,
            account="multi", quantity=2.0, currency="CNY", broker="招商", asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            asset_id="AAPL", asset_name="Apple", asset_type=AssetType.US_STOCK,
            account="multi", quantity=1.0, currency="USD", broker="IBKR", asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            asset_id="00700", asset_name="腾讯控股", asset_type=AssetType.HK_STOCK,
            account="multi", quantity=5.0, currency="HKD", broker="富途", asset_class=AssetClass.HK_ASSET,
        ),
        Holding(
            asset_id="510300", asset_name="沪深300ETF", asset_type=AssetType.EXCHANGE_FUND,
            account="multi", quantity=500.0, currency="CNY", broker="招商", asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            asset_id="USD-CASH", asset_name="美元现金", asset_type=AssetType.CASH,
            account="multi", quantity=100.0, currency="USD", broker="IBKR", asset_class=AssetClass.CASH,
        ),
        Holding(
            asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
            account="multi", quantity=280.0, currency="CNY", broker="招商", asset_class=AssetClass.CASH,
        ),
    ):
        sqlite_storage.upsert_holding(holding)

    pf = _OfflinePriceFetcher()
    monkeypatch.setattr("src.price_fetcher.PriceFetcher", lambda *_a, **_kw: pf)
    op_store = OperationStateStore(db_path=data_dir / "pm_operation_state.sqlite3", data_dir=data_dir)
    svc = PortfolioService(
        storage=sqlite_storage,
        portfolio=PortfolioManager(sqlite_storage, price_fetcher=pf),
        price_fetcher=pf,
        operation_state_store=op_store,
        default_account="multi",
    )
    client = _client(create_app(service=svc))

    # 1. Multi-currency, multi-category non-empty account
    v1_resp = client.get("/api/v1/report/full", params={"account": "multi"})
    legacy_resp = client.get("/report/full", params={"account": "multi"})
    assert v1_resp.status_code == 200
    assert legacy_resp.status_code == 200
    assert v1_resp.headers["x-pm-api-version"] == "portfolio.api.v1"

    v1_body = v1_resp.json()
    legacy_body = legacy_resp.json()
    assert v1_body["success"] is True
    assert isinstance(v1_body["generated_at"], str) and v1_body["generated_at"]
    assert isinstance(v1_body["overview"], dict)
    assert isinstance(v1_body["returns"], dict)
    assert isinstance(v1_body["top_holdings"], list) and len(v1_body["top_holdings"]) > 0
    assert isinstance(v1_body["distribution"], dict) and len(v1_body["distribution"]["by_type"]) == 3
    assert "freshness" in v1_body and v1_body["retrieved_at_utc"].endswith("Z")

    # Stock = 3000 + 1440 + 1840 = 6280, Fund = 2000, Cash = 720 + 280 = 1000, Total = 9280
    by_type = {row["type"]: row for row in v1_body["distribution"]["by_type"]}
    assert [row["type"] for row in v1_body["distribution"]["by_type"]] == ["stock", "fund", "cash"]
    assert by_type["stock"]["value"] == 6280.0
    assert by_type["fund"]["value"] == 2000.0
    assert by_type["cash"]["value"] == 1000.0
    assert abs(sum(row["ratio"] for row in v1_body["distribution"]["by_type"]) - 1.0) < 1e-9
    assert v1_body["distribution"] == {"by_type": legacy_body["distribution"]}

    sqlite_storage.upsert_holding(Holding(
        asset_id="MISSING", asset_name="Synthetic unpriced", asset_type=AssetType.A_STOCK,
        account="unpriced", quantity=100, currency="CNY", broker="offline",
    ))
    missing_bodies = [client.get(path, params={"account": "unpriced"}).json()
                      for path in ("/api/v1/report/full", "/report/full")]
    assert missing_bodies[0]["distribution"] == {"by_type": missing_bodies[1]["distribution"]}
    for body in missing_bodies:
        row = next(r for r in body["top_holdings"] if r["code"] == "MISSING")
        assert row["market_value"] is None
        assert row["weight"] is None

    # 2. Empty account (no holdings, no NAV)
    empty_v1 = client.get("/api/v1/report/full", params={"account": "empty"})
    empty_legacy = client.get("/report/full", params={"account": "empty"})
    assert empty_v1.status_code == 200
    assert empty_legacy.status_code == 200
    assert empty_v1.headers["x-pm-api-version"] == "portfolio.api.v1"
    empty_body = empty_v1.json()
    assert empty_body["success"] is True
    assert empty_body["distribution"] == {"by_type": []}
    assert empty_body["top_holdings"] == []
    assert empty_body["overview"]["total_value"] == 0
    assert "nav" not in empty_body
    assert empty_body["distribution"] == {"by_type": empty_legacy.json()["distribution"]}


def test_full_report_projection_preserves_input_and_fails_closed():
    import pytest
    from src.service.http import _project_v1_full_report
    from fastapi.exceptions import ResponseValidationError

    for rows in ([], [{"type": "stock", "value": 100, "ratio": 1}]):
        source = {"success": True, "distribution": rows}
        projected = _project_v1_full_report(source)
        assert source["distribution"] is rows
        assert projected is not source
        assert projected["distribution"] == {"by_type": rows}
        assert projected["distribution"]["by_type"] is not rows
        wrapped = {"success": True, "distribution": {"by_type": rows, "extra": 1}}
        assert _project_v1_full_report(wrapped)["distribution"] == {"by_type": rows, "extra": 1}
    for raw in (None, {}, ["bad"], {"by_type": [1]}, 7):
        service = FakePortfolioService()
        source = service.full_report(account="alice")
        source["distribution"] = raw
        service.full_report = lambda **_: source
        with pytest.raises(ResponseValidationError):
            _client(create_app(service=service)).get("/api/v1/report/full?account=alice")
        assert source["distribution"] is raw
    assert _project_v1_full_report(None) is None
    failed = {"success": False, "error": "missing FX confirmation"}
    assert _project_v1_full_report(failed) is failed


def test_full_report_errors_and_loopback_boundary():
    service = FakePortfolioService()
    service.full_report = lambda **_: {"success": False, "error": "missing FX confirmation"}
    client = _client(create_app(service=service))
    for query, status in (("?account=alice", 503), ("", 422),
                          ("?account=alice&price_timeout=0", 422),
                          ("?account=alice&price_timeout=301", 422)):
        response = client.get("/api/v1/report/full" + query)
        assert response.status_code == status
        assert response.headers["x-pm-api-version"] == "portfolio.api.v1"
        assert response.json()["success"] is False
    external = TestClient(create_app(service=service), client=("203.0.113.1", 50000))
    assert external.get("/api/v1/report/full?account=alice").status_code == 403
